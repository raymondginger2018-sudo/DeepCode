# WORKLOG-20261122 · ToDesk 远程开机（WOL）排查

> 目标：让笔记本在**彻底关机**后用手机 ToDesk 远程开机。
> 结论：**发送端 100% 正确，接收端物理不可行**——本机网卡在 S3/S5 均无待机供电。
> 状态：软件层排查完毕，待 BIOS 确认 `Deep Sleep Control` / `ErP`，否则转硬件方案。

---

## 一、环境

| 项目 | 值 |
|---|---|
| 主机 | `LAPTOP-7G6AG43E`（COLORFUL G16 Pro 游戏本） |
| 系统 | Windows 11 Build 26300 |
| 有线网卡 | Realtek PCIe GbE Family Controller（RTL8168，`PCI\VEN_10EC&DEV_8168`） |
| 网卡 MAC | `90-82-C3-4A-12-E1` |
| 本机 IP / 网关 | `192.168.1.73/24` / `192.168.1.1`（电信 LuCI 网关） |
| 手机 | `192.168.1.12`，MAC `34-79-16-33-01-FF` |
| 辅助开机设备 | `192.168.1.16`（局域网内另一台 ToDesk 在线设备） |
| ToDesk | 5.3.4.0，设备 ID `4566*****`（已脱敏），服务 `ToDesk_Service` Auto/Running |

> 脱敏说明：ToDesk 设备 ID 是对外可连的入口，已打码；MAC/IP 为局域网内部标识，保留以便复现，**请勿把本文件原样公开发布**。

---

## 二、结论（TL;DR）

1. 手机点「远程开机」后，ToDesk 会在局域网广播 **7 个魔术包**（账号下 7 台设备各一个），发往 **UDP 9090**、目的地址 `255.255.255.255`，每个包体 **102 字节**（6×`FF` + 16×MAC）。
2. 其中**包含本机 MAC `9082c34a12e1`**，已用 socket 抓包证实 `MATCH`。
3. 手机（`.12`）和辅助设备（`.16`）**都发送了**同一组包 → "局域网内需要有在线辅助设备"这一条件满足。
4. 但本机网卡在 **S5（关机）和 S3（睡眠）状态下网口 LED 均灭** → 没有 +5VSB 待机供电 → **魔术包到达不了网卡固件，WOL 物理不可行**。
5. `powercfg /lastwake` 在两次测试中均显示 **`电源按钮`**，从未出现 Realtek → 网卡未参与唤醒。

**一句话：包发得对、路走得通，但网卡没电，收不了。**

---

## 三、证据链（时间线）

| 时间 | 事件 | 证据来源 |
|---|---|---|
| 10:47:23 | `ToDesk.exe` 以 SYSTEM 身份发起关机 | 系统日志 1074 |
| 10:47:49 | 关机转换完成（S5） | Kernel-Power 109 |
| 10:58:33 | 冷启动（用户手动按电源） | Kernel-Boot 27 = 0x0 |
| 11:21:29 → 11:22:15 | S3 睡眠 → 唤醒 | Power-Troubleshooter 1：**唤醒源 Power Button** |
| 11:49:01–11:53:04 | pktmon 网卡级全量抓包（4 分钟） | 3448 条 UDP 记录 |
| 13:00:50 | 9090 端口抓到含本机 MAC 的魔术包 | `MAGIC len=102 MATCH` |
| 13:49:38 → 13:50:14 | 再次 S3 → 唤醒，**网口 LED 灭** | Power-Troubleshooter 1：**Power Button** |

### 抓包原始记录

```
34-79-16-33-01-FF > FF-FF-FF-FF-FF-FF, ethertype IPv4, length 144:
  192.168.1.12.40819 > 255.255.255.255.9090: UDP, length 102
```

```
13:00:50 MAGIC len=102 target_mac=MATCH unique=9082c34a12e1 count=16 src=192.168.1.12:40819
```

一次广播的 7 个 MAC（账号下全部设备）：

| # | MAC | 判定 |
|---|---|---|
| 1 | `fc6d77c664c9` | 其他设备 |
| **2** | **`9082c34a12e1`** | ✅ **本机有线网卡** |
| 3 | `00e04ca3d670` | 其他设备 |
| 4 | `0a002700000d` | 其他设备 |
| 5 | `fc6d77c664c5` | 其他设备 |
| 6 | `fc6d77c664c6` | 其他设备 |
| 7 | `fe6d77c664c5` | 其他设备 |

> 注意：ToDesk 用的是 **9090** 端口，不是标准 9/7。监听 9/7 会得到假阴性——这是本次排查最大的坑。

---

## 四、已排除的假设

| 假设 | 排除依据 |
|---|---|
| 手机没开「远程开机支持」 | 抓到包了，且包体正确 |
| 手机不在同一局域网 / 跨网段 | `192.168.1.12` ping 通、ARP 双向可达 |
| 路由器 AP 隔离 | 手机↔本机 ARP 与 ping 双向正常 |
| ToDesk 绑错网卡 | 包里含 `9082c34a12e1`，MATCH |
| Windows 防火墙丢包 | Public 配置文件下 python.exe 入站 Allow 规则齐全 |
| 缺"辅助开机设备" | `.12` 与 `.16` 两台设备都发了包 |
| 快速启动导致网卡断电 | `HiberbootEnabled = 0`，已关闭 |
| 驱动层 WOL 未开 | 见下表，全部为开启 |
| 网卡未被允许唤醒 | `wake_armed` 含 Realtek PCIe GbE |

### 驱动/系统侧确认项（全部正常）

```
*WakeOnMagicPacket     开启    reg=1
*WakeOnPattern         开启    reg=1
S5WakeOnLan            开启    reg=1
EnableGreenEthernet    关闭    reg=0
WolShutdownLinkSpeed   10 Mbps 优先  reg=0
PnPCapabilities        24
HiberbootEnabled       0（快速启动已关）
MSPower_DeviceEnable   True
powercfg wake_armed    含 Realtek PCIe GbE Family Controller
```

---

## 五、剩余动作

### 1. BIOS（唯一可能有救的软件开关）

S3 下网口灯灭是**反常**的，通常意味着 BIOS 的"省电总闸"开着。按优先级查找：

| 选项名 | 目标值 | 说明 |
|---|---|---|
| **`Deep Sleep Control`** / 深度睡眠 | **Disabled** | 笔记本最常见的元凶（Insyde/戴尔/联想系） |
| `ErP` / `ErP Ready` / `EuP Ready` | Disabled | 切断关机后所有待机供电 |
| `USB Power Share` / 关机充电 / Always On USB | Enabled | 部分机型靠它维持 +5VSB |
| `Wake on LAN` / `Power On by PCIe` / `Resume by LAN` | Enabled | 治本开关 |
| `Fast Boot` | Disabled | 避免跳过网卡初始化 |
| `AC Power Loss` / `State After G3` | Power On | 本机 BIOS **无此选项**（已确认） |

改完验证：正常关机 → 看网口 LED。**灯亮才值得再跑一次 WOL 测试。**

### 2. 若硬件不支持：替代方案

| 方案 | 原理 | 成本 | 适用性 |
|---|---|---|---|
| **物理按键机器人**（SwitchBot Bot） | 贴在电源键上远程按 | ~¥100 | ⭐⭐⭐⭐⭐ 与 BIOS/网卡无关，通杀 |
| DIY（ESP32 + 舵机/继电器） | 同上，自制 | ~¥20 | ⭐⭐⭐⭐ 需动手 |
| RTC 定时唤醒 | BIOS `RTC Alarm` 定点开机 | ¥0 | ⭐⭐⭐ 只能定点，不能按需 |
| 智能插座 + 来电自启 | 需 `AC Power Loss` | ~¥50 | ❌ 本机无此选项 |

---

## 六、复现用命令与脚本

### 1. 查唤醒源（每次唤醒后必跑）

```powershell
powercfg /lastwake

Get-WinEvent -LogName System -MaxEvents 3000 |
  Where-Object { $_.ProviderName -eq 'Microsoft-Windows-Power-Troubleshooter' -and $_.Id -eq 1 } |
  Select-Object -First 3 | ForEach-Object { $_.TimeCreated; $_.Message }
```

判读：
- `唤醒源: Power Button` → 人按的，WOL 未生效
- `唤醒源` 含 `Realtek PCIe GbE` → 魔术包唤醒成功

### 2. 查网卡 WOL 配置

```powershell
$nic = Get-NetAdapter | Where-Object { $_.InterfaceDescription -like '*Realtek PCIe GbE*' }
Get-NetAdapterAdvancedProperty -Name $nic.Name |
  Where-Object { $_.RegistryKeyword -in '*WakeOnMagicPacket','*WakeOnPattern','S5WakeOnLan','WolShutdownLinkSpeed','EnableGreenEthernet' } |
  Format-Table RegistryKeyword, DisplayValue, RegistryValue

powercfg /devicequery wake_armed
```

### 3. 监听魔术包（**必须是 9090**）

```python
import socket, binascii, time
TARGET = '9082c34a12e1'

s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
s.bind(('0.0.0.0', 9090))
s.settimeout(1.0)

while True:
    try:
        data, addr = s.recvfrom(2048)
    except socket.timeout:
        continue
    if len(data) >= 102 and data[:6] == b'\xff' * 6:
        body = data[6:6 + 96]
        macs = [binascii.hexlify(body[i:i + 6]).decode() for i in range(0, 96, 6)]
        print(time.strftime('%H:%M:%S'), 'MATCH' if TARGET in macs else 'MISMATCH',
              sorted(set(macs)), addr)
```

### 4. 网卡级全量抓包（管理员，可看到任意端口）

```powershell
pktmon filter remove
pktmon start --capture --comp nics --pkt-size 256 --file-name C:\tmp\wol.etl
# ……期间在手机上点「远程开机」……
pktmon stop
pktmon etl2txt C:\tmp\wol.etl --out C:\tmp\wol.txt
```

> `etl2txt` 输出是 UTF-16LE，读的时候按 `utf-16-le` 解码。

### 5. 独立发送魔术包（用于对照实验）

```python
import socket

mac = bytes.fromhex('9082c34a12e1')
packet = b'\xff' * 6 + mac * 16
s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
s.sendto(packet, ('255.255.255.255', 9))
```

---

## 七、换机排查清单（按顺序，别跳步）

1. **网卡侧**：`WakeOnMagicPacket` / `S5WakeOnLan` / `wake_armed` 三项
2. **系统侧**：快速启动关闭（`HiberbootEnabled=0`）、电源方案允许唤醒
3. **发包侧**：先在开机状态下抓包，确认魔术包**真的发出来**且 MAC 正确
   - 先用 **9090 端口**试；不是所有实现都用 9/7
4. **供电侧（最关键）**：关机后看**网口 LED**
   - 灭 → 到此为止，直接转硬件方案，别再折腾软件
   - 亮 → 才进入 BIOS 调 `Wake on LAN` / `ErP` / `Deep Sleep`
5. **验证唤醒源**：`powercfg /lastwake` 必须显示网卡，否则不算成功
6. **最后手段**：物理按键机器人（不依赖任何固件能力）

> 教训：WOL 排查应当**先看网口灯**，再谈软件。本次在软件层耗了数小时，而"灯灭"这一条 10 秒就能得到的证据本应放在最前面。

---

## 八、相关脚本位置

脚本已从临时目录迁入 `tools/wol/`，日志与证据文件也写在该目录下。

> **注意**：`tools/` 被 `.git/info/exclude` 排除（不属于本仓库提交范围），因此这三个脚本**只存在于本机**，不随仓库分发。换机器时按本节的命令片段重建即可，逻辑都在这份文档里。

| 脚本 | 用途 |
|---|---|
| `tools/wol/wol_post_wake.ps1` | 唤醒后一次性抓 lastwake + 唤醒源事件 + 引导类型，落盘 `wol_wake_evidence.txt` |
| `tools/wol/wol9090.py` | 监听 UDP **9090** 并解析魔术包 MAC，落盘 `wol9090.log` |
| `tools/wol/wol_listen.py` | 监听 9/7（本次未命中，保留作对照） |

```bash
# 用法（在仓库根目录）
python tools/wol/wol9090.py                      # 另开一个窗口
powershell -ExecutionPolicy Bypass -File tools/wol/wol_post_wake.ps1
```
