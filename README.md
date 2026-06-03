# 带宽压测

独立 Linux 终端压测工具，不属于 `PCDN-MANAGER` 项目。

## 环境要求

- Linux
- Python 3.6+
- `iperf3`
- `iproute2`

CentOS 7 安装依赖：

```bash
yum install -y iperf3 iproute
```

## 运行

```bash
cd /root/iperf_console
python3 iperf_console.py
```

## 网卡选择

支持少敲字的批量选择：

- 直接回车或输入 `all`：选择全部网卡
- 输入 `ppp`、`wan`、`eds`：按网卡名前缀批量选择
- 输入 `1-4`：选择编号 1 到 4
- 输入 `1,3,wan,ppp0`：混合选择编号、前缀和完整网卡名

## 功能

- 自动枚举本机 IPv4 网卡并过滤 `lo`
- 支持 TCP / UDP
- 支持单独上行或下行
- 支持多网卡并发或顺序压测
- 终端表格实时刷新
- 使用 `Ctrl+C` 停止当前压测

