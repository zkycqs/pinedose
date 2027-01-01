# PineDose v2.1 ——「眼见为实」老年人主动式服药与微健康督导官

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
- **双模式物理隐私分层**：
  - **严格隐私模式（默认）**：打卡后 8 秒自动扭头面壁（Pan 水平轴释放力矩、承重 Tilt 轴保持 50Hz 锁止防低头回弹）并立即清空内存视频缓存，到点再自动唤醒；**此模式不做全天持续监控，不含全天防重复吃药拦截**；
  - **全天伴随模式**：面向高龄易忘场景，镜头保持正面伴随守护，支持**全天实时防重复吃药拦截**；机身小屏显示 5 种联动电子大眼睛（轻触切换大眼睛/实景，右上角 1.5s 防误触退出）。

## 二、v2.1 新增核心特性（含 v2.0 升级）

1. **漏服超时升级状态机 + 飞书重试与真实落库**
   - 提醒进入 `searching / waiting_intake` 超过设定阈值（默认 15 分钟，`PINEDOSE_MISSED_ESCALATE_SEC` 可配）仍未完成时，自动流转为 `missed` 状态并推送 **🚨 漏服超时升级红卡** 通知家属；
   - 飞书推送支持最多 3 次指数退避重试，发送成功后真实回调更新 SQLite `intake_logs.feishu_sent = 1`，杜绝静默失败。
2. **主动下一最佳视角（Active Next-Best-View）**
   - 当识别到 `occluded_bottle`（药瓶标签被手指遮挡）或画面模糊时，云台不再只靠口头提示，而是通过 `POST /api/gimbal/nbv_peek` **自动交替小步侧转 ±12° 与俯仰 ±4° 微调（限位 `[82°, 100°]`）**，在安全限位内主动换角度看清标签。
3. **代码级面壁隐私清缓存 + 断网/429 降级保底**
   - 检测到云台进入物理面壁态时，`RollingBlackbox` 立即清空内存中全部环形视频帧缓冲并暂停采帧（`privacy_cache_cleared = true`），唤醒后自动恢复；
   - 当云端 VLM 断网或命中 HTTP 429 冷却时，端侧 AprilTag `#0` 连续确认自动触发 **离线降级保底打卡**（标记「离线降级·待家属确认」并推橙色飞书卡片），避免断网导致无法打卡。
4. **独立 `/elder` 长辈大字速查页**
   - 新增高对比亮色大字页 `GET /elder`（字号 ≥28px~40px），零视频流负担，老人手机打开即可一眼看清「下一次吃药时间 + 今日进度 ✓/✗ + 一键大字语音播报」。
5. **零配置插电即连 + VoxCPM2 母带锁音 + 7×24 护盘加固（v2.0 基础）**
   - 自动发现当前 WLAN 网段松果 CAM、`:18081` 视频反代与 3 秒断流重连、启动自动给鲁班猫 2 校时；
   - `fixed_voice_ref.wav` 母带全局锁音（0.05s 秒播缓存）、黑匣子 3 格证据链拼图、SQLite WAL + 5 秒批量落盘护盘、抓拍滚删 200 张、全仓 34 项单元测试全绿。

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
