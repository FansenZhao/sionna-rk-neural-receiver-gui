# NRX Web GUI

Sionna RK 神经网络接收机的中文、只读 Web 监控界面。直接接入运行中的 `oai-gnb`，无需重建镜像、启用额外 xApp 或重启基站。前后端均不依赖第三方库/CDN，后端使用 Python 3 标准库。

## 启动

在项目根目录执行：

```bash
python3 plugins/neural_receiver/webgui/server.py
```

浏览器访问 **http://127.0.0.1:8090**。需要 Python 3.11+、Docker CLI 以及当前用户访问 Docker 的权限。`nvidia-smi` 可选；不支持的 GPU 指标显示为空。

自定义配置与监听地址：

```bash
python3 plugins/neural_receiver/webgui/server.py \
  --host 127.0.0.1 --port 8090 \
  --container oai-gnb --env config/b200/.env --interval 2
```

默认仅监听本机，没有写配置或执行基站操作的 API。如需远程访问，推荐 SSH 隧道：

```bash
ssh -L 8090:127.0.0.1:8090 airan@基站主机
```

随后在客户端打开 `http://127.0.0.1:8090`。也可显式使用 `--host 0.0.0.0` 供可信局域网访问；服务没有内置登录认证。

使用 systemd 用户服务在后台运行（不设置开机自启）：

```bash
systemd-run --user --unit=sionna-nrx-webgui \
  --description='Sionna NRX read-only Web GUI' \
  --property=Restart=on-failure \
  /usr/bin/python3 /home/airan/sionna-rk/plugins/neural_receiver/webgui/server.py

systemctl --user status sionna-nrx-webgui
journalctl --user -u sionna-nrx-webgui
systemctl --user stop sionna-nrx-webgui
```

修改安装位置时替换绝对路径。一个端口只启动一个实例。

## 可以查看什么

- 接收机状态：NRX 推理中、QPSK 传统路径、等待推理、插件未加载、接收机异常、容器离线。
- NRX 指标：平均处理时延、推理次数/秒、PRB/秒、每 PRB 处理耗时。
- UE 指标：上行 MAC 吞吐量、BLER、MCS、调制阶数、PRB、PUSCH SNR、累计 HARQ 轮次、UL 错误与 DTX。
- 运行参数：进程实际加载的 `.so`、实际接收机参数、UL MCS 上限、工作线程；与 `.env` 配置不同会显示提示。
- 模型与无线配置：模型路径、宿主机文件大小、源码模型接口、频段、PRB、子载波间隔、时隙长度。
- GPU：整卡利用率、显存（如果设备提供）、温度、功率；GB10 等共享内存设备的 `N/A` 不会伪装为零。
- 支持 UE 切换、最近 1/5/15 分钟曲线、暂停/继续显示、日志筛选、JSON 快照和所选 UE 的 CSV 导出。

## 当前 `_trt` 实现的重要行为

```dotenv
GNB_EXTRA_OPTIONS="--loader.receiver.shlibversion _trt --MACRLCs.[0].ul_max_mcs 10"
```

`ul_max_mcs 10` 是调度上限，并不强制所有传输使用 MCS 10。`src/nr_receiver_trt.c` 的 `receiver_compute_llr()` 在 `qam_mod_order < 4` 时返回 0，使用传统处理；当前神经网络处理 `Qm = 4`（16-QAM）。因此已加载 `libreceiver_trt.so`、但 UE 处于 MCS 0 / QPSK 且没有 NRX 推理统计，是合理状态。

界面不自动产生上行业务、不改变 MCS，也不重启 gNB。16-QAM 业务产生 `infer / s @ ... us / infer` 日志后，NRX 指标会自动显示。UE 表中的路径根据 Qm 推断，不把它当作单 UE 的实际推理证明；现有 NRX 日志是所有工作线程的整体统计。

## 指标来源与含义

| 数据 | 来源 | 含义 / 限制 |
| --- | --- | --- |
| 插件已加载 | 容器内 `nr-softmodem` 的 `/proc/PID/maps` | 与仅检查 `.env` 区分；每 5 个采集周期检查一次 |
| NRX 时延 / 速率 | `docker logs --follow --timestamps`，`VISUALIZE_STATS` 输出 | 读取原实现的统计值；时延包含输入预处理、TensorRT 调用和输出转换，不是纯 GPU 内核耗时，也不是端到端无线时延 |
| 上行吞吐量 | `UE ... MAC: TX ... RX ... bytes` | gNB RX 字节增量 × 8 / 实际日志时间间隔，单位 Mbps；不是应用层 goodput |
| BLER / SNR / MCS | `UE ... ulsch_rounds ...` | OAI 原始 UL 指标；BLER 展示为百分比，CSV 中为 0–1 比率 |
| HARQ / 错误 / DTX | 同上 | OAI 累计计数，不按瞬时速率解释 |
| GPU | `nvidia-smi --query-gpu` | 整卡数据，可能包含其他工作负载；不代表 NRX 单独占用 |
| 模型与无线参数 | `.env`、其 `GNB_CONFIG`、`receiver_trt.config`、源码约束 | 明确标记为磁盘/源码信息，不宣称已验证运行中引擎结构或精度 |

数据超过 10 秒未更新时，实时指标置空，历史曲线保留。NRX 没有日志可能代表空闲、QPSK 回退，或构建未启用 `VISUALIZE_STATS`；不会生成虚构指标。初次读取吞吐量、计数器回退或间隔过长时，不计算错误速率。容器重启后清除旧的 UE 计数和历史。

UE 注册到核心网不等于持续保持 RRC 连接。没有拨号/数据业务时，核心网可以释放 RRC，gNB 随后停止输出该 UE 的 MAC 统计。界面解析 `RRCSetupComplete` / `RRC Release` / `Remove UE context`，释放后立即清空实时指标，保留最近 24 小时最多 128 条 RNTI 记录并标注“RRC 已释放”。这些是历史连接，不是核心网注册设备清单；同一设备重新接入可能获得不同 RNTI。默认自动选择活跃 UE，手动选择历史连接后保留该选择。

RM520N-GL 等模组在重启后可能处于“registered”但未拨号。可在连接模组的主机检查 `mmcli -L`、`nmcli device status` 和 `ip -4 address show wwan0`。需要匹配核心网 DNN 的 APN（本项目为 `oai`）以及实际的数据连接，才会有持续上行统计。

默认每 2 秒采集一次，保留最多 900 个内存历史点（约 30 分钟），服务重启后清空。启动时回读最多 4,000 行日志以识别当前状态，趋势从监控服务启动后开始记录。JSON 导出全部保留历史；CSV 导出当前选择的 UE 和时间范围。日志和曲线时间使用浏览器本地时区，CSV 时间为 UTC。

服务只读日志、容器状态、进程参数/映射和配置；不读取完整环境变量给前端，也没有任意命令或文件读取接口。

## 测试

```bash
python3 -m unittest discover -s plugins/neural_receiver/webgui/tests -v
```

覆盖真实格式的 OAI/NRX 日志解析、Docker 时间戳、QPSK 回退、NaN/Inf、计数器重置、过期数据、多 UE、配置解析和 HTTP 路由。

API：`GET /api/state` 返回当前数据与历史；`GET /api/export` 下载 JSON；`GET /api/health` 检查 Web 服务（不代表 gNB 健康）。
