# PineDose v2.0 ——「眼见为实」老年人主动式服药与微健康督导官

> 🏆 **OpenBMB 火种计划 S2（智能硬件赛道）「最佳案例奖」获奖作品**。基于 **MiniCPM-V** 多模态视觉理解与 **VoxCPM2** 母带锁音语音合成，打造一台会主动转身找人、亲眼看着老人把药吃完、自动推送家属飞书卡片、并严格守护物理隐私的桌面陪伴机器人。

## 一、为什么是「眼见为实」

传统智能药盒或固定摄像头方案普遍存在几个短板：老人要凑到固定机位、拍一张药盒就判定吃了、拿错药或重复吃难以及时拦阻，而且镜头 24 小时对着老人缺乏隐私边界。

PineDose 把「提醒吃药」做成一台**具身主动式桌面机器人**：
- **主动找你，而不是等你凑过来**：平时物理面壁休息；到点自动语音呼叫并左右巡视寻人，找到人后平滑锁定。
- **亲眼看着动作闭环 + 3 格时间轴证据链**：两阶段「先判物体类别、再判动作」+ 时序状态机投票；每次打卡自动从黑匣子抽取 **T-6s / T-3s / DONE 三格连拍证据链**，直观呈现「举瓶/持杯 → 送服/喝水 → 动作完成」。
- **拿错拦得住，换对接得上**：
  - 拿错药 → 摇头拦阻 + 语音提醒「拿错啦，换蓝绿瓶！」+ 红色高优飞书告警；
  - 标签被挡看不清 → 主动提示「没看清，转一下瓶身。」；
  - 换回正确药瓶 → 主动播报「换对啦，喝水送服。」并轻点头，开启服药窗口；
  - 端杯喝水 → 在服药窗口内合龙为**吃药打卡完成**；独立喝水则等**放下杯子**才确认打卡。
- **严格物理隐私**：打卡后 8 秒自动扭头面壁（Pan 水平轴释放力矩、承重 Tilt 轴保持 50Hz 锁止防低头回弹），到点再自动唤醒；机身小屏显示 5 种联动电子大眼睛（轻触切换大眼睛/实景，防误触退出）。

## 二、v2.0 新增核心特性

1. **零配置插电即连（自动发现 + 视频反代 + 自动校时）**
   - `pc_bridge.py` 启动时自动扫描当前 WLAN 网段锁定松果 CAM（`:8091`），无需换热点改 IP；
   - 本机 `:18081` 统一反代 `/video`（MJPEG 流，支持 `/api/video/abort` 防切页挂起）与 `/api/tune`，前端新增 3 秒断流自动重连；
   - 启动自动同步本机精准时间到无外网/无 RTC 电池的鲁班猫 2（`POST /api/system/sync_time`），确保打卡日期准确。
2. **VoxCPM2 全局母带锁音 + 精简干脆语音**
   - 全部 21 条高频提示语使用同一段参考音频母带（`fixed_voice_ref.wav`）锁定声线，彻底消除纯文本描述模式的音色随机漂移，并离线磁盘缓存实现 0.05s 秒播。
3. **飞书家属群全量彩色卡片推送**
   - 经由有外网的 PC 中继桥自动推送 4 类交互式卡片（✅ 吃药绿卡、💧 喝水蓝卡、🚨 拿错药红卡、⚠️ 防重吃橙卡），附带今日实时进度，支持可选 HMAC-SHA256 加签；Webhook 仅本地存储（`feishu_config.json` 已加入 `.gitignore`），配置写入接口限本机 `127.0.0.1` 访问。
4. **7×24 长期运行可靠性加固**
   - `storage.py` 开启 SQLite WAL 模式，20Hz 心跳内存聚合每 5 秒批量落盘（eMMC 写入降低约 99%），优雅退出自动 `flush()`，抓拍目录自动滚删保留最新 200 张；
   - `pc_bridge.py` 连续 `ignore` 空闲自动 4.5s 退避 + 命中 HTTP 429 冷却 12s，杜绝限流；
   - 前台语音工具接口 `/api/tools/request_verify_intake` 实现安全降权，仅依据后台视觉守门员证据池裁决，杜绝仅凭口头打卡。

## 三、三端协同架构

```text
[松果 CAM (MaixCAM2 / AX630C)]  --UDP :8081 / HTTP-->  [Windows PC 中继桥 pc_bridge.py]  <--HTTP :8080-->  [鲁班猫 2 (RK3568)]
  :8091 MJPEG /health /api/tune                        自动发现松果CAM + /video反代(:18081)              硬件 PWM 云台 + 定时提醒
  YOLO11n-Pose 嘴+手追踪                               MiniCPM-V 两阶段核验 + TemporalActionFSM         SQLite (WAL) 计划与防重
  AprilTag 36ms 防错码                                 VoxCPM2 母带锁音缓存 + 飞书彩色卡片推送           自动校时 + 视觉证据池
  电子大眼睛 face_ui + 喇叭 speaker_srv(:8092)          近 120s 黑匣子 + 3 格证据链拼接                   三套前端看板 (/ 与 /themes)
```

- **端口说明**：鲁班猫 2 提供 `:8080`（Web 控制台与 API）和 UDP `:8081`；PC 中继桥提供 `:18080`（转发鲁班猫 2 HTTP）、UDP `:8081`（转发追踪）、`:18081`（视频反代 `/video`、播音、VLM 核验、黑匣子与飞书测试）。

## 四、目录结构

```text
pc_bridge.py                  PC 中继桥：自动发现、视频反代、VLM 核验、3格证据链、母带锁音、飞书推送
action_fsm.py                 TemporalActionFSM：两阶段映射、投票窗口、换对纠偏、放下杯子打卡
blackbox_recorder.py          近 120s 环形视频帧+信号记录、前情帧回溯与交互式 HTML 回放导出
local_bottle_classifier.py    本地辅助分类逻辑
一键启动_PineDose.bat          一键拉起中继桥并打开控制台（使用相对路径，零硬编码）
一键收工_释放云台.bat          安全释放双轴云台力矩
pineacam_app/                 松果 CAM 端程序
  ├─ main.py                  YOLO11n-Pose 追踪、抬手连拍、AprilTag 识别、MJPEG 推流、防误触切屏
  ├─ tracker_core.py          OneEuroFilter + 双轴追踪器 + UDP 客户端
  ├─ face_ui.py               5 种拟人电子大眼睛渲染
  └─ speaker_srv.py           :8092 WAV 播音与音量控制
rk3568_server/                鲁班猫 2 后端
  ├─ server.py                HTTP :8080、提醒与隐私状态机、自动校时、降权核验证据池
  ├─ gimbal.py                SysfsPwmAxis、S 曲线平滑、Slew Guard、位姿持久化
  ├─ pinedose.py              SQLite 计划、防吃错、防重吃、证据墙
  ├─ storage.py               SQLite WAL 省流统计、5s 批量落盘护盘、抓拍滚删
  ├─ feishu.py                飞书卡片构造工具
  ├─ udp_receiver.py          低延迟 UDP 追踪包接收
  ├─ static/                  主控制台 index.html 与三风格切换台 styles_demo.html
  └─ tests/test_server.py     后端 18 项回归单元测试
deploy/                       systemd 开机自启服务配置（pinedose-server / pinedose-tracker）
tests/                        状态机、纠偏与 v2.0 证据链/飞书 10 项离线单元测试
```

## 五、运行与测试

1. 配置环境变量（严禁硬编码进代码）：
   - `MAP_API_KEY`：OpenBMB MAP 平台 API Key（用于 MiniCPM-V 与 VoxCPM2）；
   - 可选 `FEISHU_WEBHOOK_URL` / `FEISHU_WEBHOOK_SECRET`：飞书自定义机器人 Webhook（也可写入本地 `feishu_config.json`）；
   - 可选 `PINEACAM_HOST`：不设置时中继桥自动发现当前 WLAN 网段内的松果 CAM。
2. 部署鲁班猫 2：上传 `rk3568_server/` 并启用 `pinedose-server.service`（参考 `deploy/`）。
3. 部署松果 CAM：上传 `pineacam_app/` 并启用 `pinedose-tracker.service` 与 `:8092` 播音服务。
4. 在 PC 启动中继桥：`python pc_bridge.py 0.0.0.0`（或双击 `一键启动_PineDose.bat`）。
5. 运行全仓 28 项单元测试：
   ```bash
   python -m unittest discover -s rk3568_server/tests -v
   python -m unittest discover -s tests -v
   ```

## 六、开源协议

本项目采用 [MIT License](LICENSE) 开源。
