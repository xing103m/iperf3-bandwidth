#!/usr/bin/env python3
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
from collections import namedtuple


DEFAULT_SERVER = "115.29.234.120"
DEFAULT_PORT = 5201
DEFAULT_DURATION = 30
DEFAULT_PARALLEL = 1
DEFAULT_REPORT_MBPS = 100
VIRTUAL_PREFIXES = ("lo", "virbr", "docker", "br-", "veth", "tun", "tap")
RED = "\033[31m"
RESET = "\033[0m"

Interface = namedtuple("Interface", ["name", "ipv4"])
Config = namedtuple("Config", ["server", "port", "duration", "parallel", "protocol", "report_mbps", "direction", "mode"])
Result = namedtuple("Result", ["status", "avg_mbps", "peak_mbps", "jitter_ms", "loss_percent", "error"])


class Job(object):
    def __init__(self, interface, config):
        self.interface = interface
        self.config = config
        self.process = None
        self.status = "等待"
        self.result = None
        self.error = ""
        self._stop_requested = False
        self._lock = threading.Lock()

    def command(self):
        args = [
            "iperf3",
            "-c",
            self.config.server,
            "-p",
            str(self.config.port),
            "-B",
            self.interface.ipv4,
            "-t",
            str(self.config.duration),
            "-P",
            str(self.config.parallel),
            "-J",
        ]
        if self.config.direction == "download":
            args.append("-R")
        args.extend(["-b", "{}M".format(self.config.report_mbps)])
        if self.config.protocol == "udp":
            args.append("-u")
        return args

    def run(self):
        self.status = "运行中"
        try:
            with self._lock:
                self.process = subprocess.Popen(
                    self.command(),
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    universal_newlines=True,
                    preexec_fn=os.setsid if hasattr(os, "setsid") else None,
                )
            stdout, stderr = self.process.communicate()
            if self._stop_requested:
                self.status = "已停止"
                self.result = Result("已停止", None, None, None, None, "用户停止")
            elif self.process.returncode == 0:
                self.result = parse_iperf_json(stdout, self.config)
                self.status = self.result.status
            else:
                self.status = "失败"
                self.result = Result("失败", None, None, None, None, parse_iperf_error(stdout, stderr))
        except OSError as exc:
            self.status = "失败"
            self.result = Result("失败", None, None, None, None, str(exc))
        finally:
            with self._lock:
                self.process = None

    def stop(self):
        self._stop_requested = True
        with self._lock:
            if self.process and self.process.poll() is None:
                try:
                    os.killpg(os.getpgid(self.process.pid), signal.SIGTERM)
                except Exception:
                    self.process.terminate()


def main():
    require_linux_tools()
    while True:
        clear_screen()
        print_title()
        interfaces = list_interfaces()
        if not interfaces:
            print("未找到可用的非 lo IPv4 网卡。")
            return 1

        selected = choose_interfaces(interfaces)
        if not selected:
            print("未选择任何网卡。")
            return 1

        config = read_config(len(selected))
        jobs = [Job(interface, config) for interface in selected]
        run_jobs(jobs, config)

        again = prompt("是否继续压测？输入 y 继续", "n").strip().lower()
        if again != "y":
            return 0


def require_linux_tools():
    if shutil.which("ip") is None:
        print("错误：未找到 ip 命令，请先安装 iproute2。")
        sys.exit(1)
    if shutil.which("iperf3") is None:
        print("错误：未找到 iperf3，请先安装 iperf3。")
        sys.exit(1)


def print_title():
    print("=" * 78)
    print(" 带宽压测")
    print("=" * 78)


def list_interfaces():
    interfaces = []
    for command, parser in (
        (["ip", "-o", "-4", "addr", "show"], parse_ip_one_line),
        (["ip", "-br", "addr"], parse_ip_brief),
        (["ip", "-j", "addr"], parse_ip_json),
        (["ip", "addr"], parse_ip_addr),
    ):
        try:
            result = subprocess.run(
                command,
                check=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                universal_newlines=True,
            )
            interfaces = merge_interfaces(interfaces, parser(result.stdout))
        except Exception:
            pass
    return interfaces


def merge_interfaces(existing, new_items):
    merged = list(existing)
    seen = set(["{}|{}".format(item.name, item.ipv4) for item in merged])
    for item in new_items:
        key = "{}|{}".format(item.name, item.ipv4)
        if key not in seen:
            merged.append(item)
            seen.add(key)
    return merged


def parse_ip_one_line(raw):
    interfaces = []
    for line in raw.splitlines():
        match = re.match(r"^\d+:\s+([^ ]+)\s+inet\s+(\d+\.\d+\.\d+\.\d+)(?:/\d+)?\b", line)
        if match:
            name = clean_interface_name(match.group(1))
            if name != "lo":
                interfaces.append(Interface(name, match.group(2)))
    return interfaces


def parse_ip_brief(raw):
    interfaces = []
    for line in raw.splitlines():
        parts = line.split()
        if len(parts) < 3:
            continue
        name = clean_interface_name(parts[0])
        if name == "lo":
            continue
        for value in parts[2:]:
            match = re.match(r"^(\d+\.\d+\.\d+\.\d+)(?:/\d+)?$", value)
            if match:
                interfaces.append(Interface(name, match.group(1)))
                break
    return interfaces


def parse_ip_json(raw):
    data = json.loads(raw)
    interfaces = []
    for item in data:
        name = item.get("ifname", "")
        if not name or name == "lo":
            continue
        for addr in item.get("addr_info", []):
            if addr.get("family") == "inet" and addr.get("local"):
                interfaces.append(Interface(name, addr["local"]))
    return interfaces


def parse_ip_addr(raw):
    interfaces = []
    current_name = ""
    for line in raw.splitlines():
        header = re.match(r"^\d+:\s+([^:@]+)", line)
        if header:
            current_name = header.group(1)
            if current_name == "lo":
                current_name = ""
            continue
        if not current_name:
            continue
        inet = re.search(r"\binet\s+(\d+\.\d+\.\d+\.\d+)(?:/\d+)?\b", line)
        if inet:
            interfaces.append(Interface(current_name, inet.group(1)))
    return interfaces


def clean_interface_name(name):
    return name.split("@", 1)[0].rstrip(":")


def choose_interfaces(interfaces):
    print("\n可用网卡：")
    for index, interface in enumerate(interfaces, 1):
        print("  {:>2}. {:<16} {}".format(index, interface.name, interface.ipv4))
    print("\n选择方式：")
    print("  直接回车/auto      自动选择常用网卡，排除 virbr/docker/veth 等虚拟网卡")
    print("  all                选择全部网卡")
    print("  ppp/wan/eds        按网卡名前缀批量选择")
    raw = prompt("请选择网卡", "auto").strip().lower()
    selected, errors = parse_interface_selection(raw, interfaces)
    if errors:
        print("\n选择有误：")
        for error in errors:
            print("  - {}".format(error))
        return []
    print("\n已选择 {} 个网卡：{}".format(len(selected), ", ".join([item.name for item in selected])))
    return selected


def parse_interface_selection(raw, interfaces):
    if not raw or raw == "auto":
        return auto_interfaces(interfaces), []
    if raw == "all":
        return interfaces, []

    selected = []
    selected_keys = set()
    errors = []
    max_index = len(interfaces)

    for part in raw.split(","):
        token = part.strip().lower()
        if not token:
            continue

        matched = []
        if token == "all":
            matched = interfaces
        elif re.match(r"^\d+-\d+$", token):
            start_text, end_text = token.split("-", 1)
            start = int(start_text)
            end = int(end_text)
            if start > end:
                start, end = end, start
            if start < 1 or end > max_index:
                errors.append("编号范围 {} 超出 1-{}".format(token, max_index))
                continue
            matched = interfaces[start - 1:end]
        elif token.isdigit():
            index = int(token)
            if index < 1 or index > max_index:
                errors.append("编号 {} 超出 1-{}".format(index, max_index))
                continue
            matched = [interfaces[index - 1]]
        else:
            exact = [item for item in interfaces if item.name.lower() == token]
            prefix = [item for item in interfaces if item.name.lower().startswith(token)]
            matched = exact or prefix
            if not matched:
                errors.append("未匹配到网卡或前缀：{}".format(token))
                continue

        for interface in matched:
            key = "{}|{}".format(interface.name, interface.ipv4)
            if key not in selected_keys:
                selected.append(interface)
                selected_keys.add(key)

    return selected, errors


def auto_interfaces(interfaces):
    selected = []
    for interface in interfaces:
        name = interface.name.lower()
        if name.startswith(VIRTUAL_PREFIXES):
            continue
        selected.append(interface)
    return selected or interfaces


def read_config(selected_count):
    print("\n压测参数：")
    server = prompt("服务端地址", DEFAULT_SERVER)
    port = prompt_int("端口", DEFAULT_PORT)
    duration = prompt_int("压测时长（秒）", DEFAULT_DURATION)
    parallel = prompt_int("并发流数量", DEFAULT_PARALLEL)
    protocol = prompt_choice("协议 tcp/udp", "tcp", ["tcp", "udp"])
    report_mbps = prompt_int("上报带宽 Mbps", DEFAULT_REPORT_MBPS)
    direction = prompt_direction()
    mode = prompt_mode(selected_count)
    return Config(server, port, duration, parallel, protocol, report_mbps, direction, mode)


def prompt_direction():
    raw = prompt("方向：1=上行 2=下行", "1").strip().lower()
    if raw in ("1", "u", "up", "upload", "上行"):
        return "upload"
    if raw in ("2", "d", "down", "download", "下行"):
        return "download"
    print("方向无效，已使用默认：上行")
    return "upload"


def prompt_mode(selected_count=0):
    default = "2" if selected_count != 1 else "1"
    raw = prompt("多网卡模式：1=并发 2=顺序", default).strip().lower()
    if raw in ("1", "c", "concurrent", "并发"):
        return "concurrent"
    if raw in ("2", "s", "sequential", "顺序"):
        return "sequential"
    print("模式无效，已使用默认：并发")
    return "concurrent"


def run_jobs(jobs, config):
    stop_event = threading.Event()
    threads = []

    def signal_handler(signum, frame):
        stop_event.set()
        for job in jobs:
            job.stop()

    old_handler = signal.signal(signal.SIGINT, signal_handler)
    try:
        if config.mode == "sequential":
            for job in jobs:
                if stop_event.is_set():
                    break
                thread = threading.Thread(target=job.run)
                thread.daemon = True
                threads = [thread]
                thread.start()
                render_until_done(jobs, threads, stop_event)
        else:
            for job in jobs:
                thread = threading.Thread(target=job.run)
                thread.daemon = True
                threads.append(thread)
                thread.start()
            render_until_done(jobs, threads, stop_event)
    finally:
        signal.signal(signal.SIGINT, old_handler)

    render_table(jobs, final=True)


def render_until_done(jobs, threads, stop_event):
    while any(thread.is_alive() for thread in threads):
        render_table(jobs, final=False)
        time.sleep(1)
    for thread in threads:
        thread.join()
    render_table(jobs, final=False)


def render_table(jobs, final):
    clear_screen()
    print_title()
    print("Ctrl+C 停止\n")
    rows = []
    for job in jobs:
        result = job.result
        rows.append([
            job.interface.name,
            job.interface.ipv4,
            direction_label(job.config.direction),
            job.status,
            speed_fmt(job.config.report_mbps),
            speed_fmt(result.avg_mbps if result else None),
            speed_fmt(result.peak_mbps if result else None),
            satisfaction_fmt(result.avg_mbps if result else None, job.config.report_mbps),
            fmt(result.jitter_ms if result else None),
            fmt(result.loss_percent if result else None),
            trim(result.error if result else job.error, 18),
        ])
    print_table(["网卡名", "IP", "方向", "状态", "上报带宽", "平均速率", "峰值速率", "满意度", "抖动", "丢包", "错误"], rows)
    if final:
        print("\n完成。")


def parse_iperf_json(raw, config):
    data = json.loads(raw)
    if data.get("error"):
        return Result("失败", None, None, None, None, str(data["error"]))

    peak_bps = 0.0
    for interval in data.get("intervals", []):
        summary = interval.get("sum", {})
        peak_bps = max(peak_bps, float(summary.get("bits_per_second") or 0))

    end = data.get("end", {})
    if config.protocol == "udp":
        summary = end.get("sum_received") if config.direction == "download" else end.get("sum")
        summary = summary or end.get("sum_sent") or {}
    else:
        summary = end.get("sum_received") if config.direction == "download" else end.get("sum_sent")
        summary = summary or end.get("sum") or {}

    average_bps = float(summary.get("bits_per_second") or 0)
    jitter = summary.get("jitter_ms")
    loss = summary.get("lost_percent")
    return Result(
        "成功",
        round(average_bps / 1000000, 2),
        round(peak_bps / 1000000, 2) if peak_bps else None,
        round(float(jitter), 3) if jitter is not None else None,
        round(float(loss), 3) if loss is not None else None,
        "",
    )


def parse_iperf_error(stdout, stderr):
    try:
        data = json.loads(stdout)
        if data.get("error"):
            return human_error(str(data["error"]))
    except Exception:
        pass
    return human_error(stderr.strip() or stdout.strip() or "iperf3 执行失败")


def human_error(error):
    text = error.strip()
    lower = text.lower()
    if "server is busy" in lower:
        return "服务端忙，请用顺序模式"
    if "control socket" in lower:
        return "控制连接失败"
    if "unable to connect" in lower:
        return "无法连接服务端"
    if "bind failed" in lower or "cannot assign requested address" in lower:
        return "绑定网卡IP失败"
    return text


def prompt(label, default):
    raw = input("{} [{}]: ".format(label, default))
    return raw if raw.strip() else str(default)


def prompt_int(label, default):
    while True:
        raw = prompt(label, default)
        try:
            value = int(raw)
            if value > 0:
                return value
        except ValueError:
            pass
        print("{} 必须是正整数。".format(label))


def prompt_choice(label, default, choices):
    while True:
        raw = prompt(label, default).strip().lower()
        if raw in choices:
            return raw
        print("请输入以下选项之一：{}".format(", ".join(choices)))


def fmt(value):
    return "-" if value is None else str(value)


def speed_fmt(value):
    return "-" if value is None else "{:.1f}Mb/s".format(float(value))


def direction_label(direction):
    return "上行" if direction == "upload" else "下行"


def print_table(headers, rows):
    widths = []
    for index, header in enumerate(headers):
        values = [display_width(row[index]) for row in rows]
        widths.append(max([display_width(header)] + values))

    border = "+" + "+".join(["-" * (width + 2) for width in widths]) + "+"
    print(border)
    print("| " + " | ".join([pad(headers[index], widths[index]) for index in range(len(headers))]) + " |")
    print(border)
    for row in rows:
        print("| " + " | ".join([pad(row[index], widths[index]) for index in range(len(row))]) + " |")
    print(border)


def pad(value, width):
    raw = str(value)
    text = strip_ansi(raw)
    return raw + " " * (width - display_width(text))


def display_width(value):
    width = 0
    for char in strip_ansi(str(value)):
        width += 2 if ord(char) > 127 else 1
    return width


def strip_ansi(value):
    return re.sub(r"\033\[[0-9;]*m", "", value)


def satisfaction_fmt(avg_mbps, report_mbps):
    if avg_mbps is None or not report_mbps:
        return "-"
    percent = float(avg_mbps) / float(report_mbps) * 100.0
    text = "{:.1f}%".format(percent)
    if percent < 95.0:
        return RED + text + RESET
    return text


def trim(value, max_len):
    if not value:
        return ""
    if len(value) <= max_len:
        return value
    return value[: max_len - 3] + "..."


def clear_screen():
    sys.stdout.write("\033[2J\033[H")
    sys.stdout.flush()


if __name__ == "__main__":
    sys.exit(main())
