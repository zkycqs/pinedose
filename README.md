# PineDose ——「眼见为实」老年人主动式服药与微健康督导官

> OpenBMB **火种计划 S2（智能硬件赛道）** 参赛作品。基于 **MiniCPM-V** 多模态视觉理解与 **VoxCPM2** 语音合成，打造一台会主动转身找人、亲眼看着老人把药吃完、并严格守护隐私的桌面陪伴机器人。

## 一、为什么是「眼见为实」

传统智能药盒或固定摄像头方案普遍存在几个短板：老人要凑到固定机位、拍一张药盒就判定吃了、拿错药或重复吃难以及时拦阻，而且镜头 24 小时对着老人缺乏隐私边界。

PineDose 把「提醒吃药」做成一台**具身主动式桌面机器人**：
- **主动找你，而不是等你凑过来**：平时物理面壁休息；到点自动语音呼叫并左右巡视寻人，找到人后平滑锁定。
- **亲眼看着动作闭环，而非静态 OCR**：两阶段「先判物体类别、再判动作」+ 时序状态机投票，区分错药瓶、正确瓶、水杯与标签遮挡。
- **拿错拦得住，换对接得上**：
  - 拿错药 → 摇头拦阻 + 语音提醒 + 写入防吃错证据墙；
  - 标签被挡看不清 → 主动提示「标签没看清，转过来我看看」；
  - 换回正确药瓶 → 主动播报「换对啦！请喝水送服。」并轻点头，开启服药窗口；
  - 端杯喝水 → 在服药窗口内合龙为**吃药打卡完成**；独立喝水则等**放下杯子**才确认打卡。
- **严格物理隐私**：打卡后 8 秒自动扭头面壁（Pan 水平轴释放力矩、承重 Tilt 轴保持 50Hz 锁止防低头回弹），到点再自动唤醒；机身小屏显示 5 种联动电子大眼睛（日常灵动、寻人中、开心、警告、睡眠）。

## 二、三端协同架构

```text
[松果 CAM (MaixCAM2 / AX630C)]  --UDP :8081 / HTTP-->  [Windows PC 中继桥 pc_bridge.py]  <--HTTP :8080-->  [鲁班猫 2 (RK3568)]
  :8091 MJPEG /health /api/tune                        端云 VLM 核验 / VoxCPM2 语音缓存                硬件 PWM 云台 + 定时提醒
  YOLO11n-Pose 嘴+手追踪                               TemporalActionFSM 投票状态机                  SQLite 计划与防重
  AprilTag 36ms 防错码                                 近 120s 黑匣子视频+信号记录                    三套前端看板 (/ 与 /themes)
  电子大眼睛 face_ui + 喇叭 speaker_srv
```

- **端侧 0-Token 初筛**：持续本地 YOLO11n-Pose 追踪（20Hz UDP 驱动云台），只在抬手进入核验区或 AprilTag 白名单码命中时触发云端核验，实测**帧节省率约 99.98%、Token 节省率约 99.99%**。
- **云端精细核验**：调用 **MiniCPM-V 多模态系列**（通过 OpenBMB MAP API），输入双帧动作连拍 + 240×240 手部持物局部特写，输出 `stage1_object × stage2_action` 结构化 JSON，交由 `action_fsm.py`（`TemporalActionFSM`）做滑动窗口多数投票、服药窗口管理与冷却防重。
- **语音合成**：**VoxCPM2** 统一音色播报，内置高频提示语预合成磁盘缓存实现秒播。

## 三、核心亮点

1. **具身双轴云台与防冲击控制**
   - Pan 9°–171°、Tilt 45°–135°，端侧 `OneEuroFilter` + PD 滞回双死区 + 单帧跳变限幅；
   - RK3568 侧 50Hz 控制环做 S 曲线限速与加速度限制，sysfs PWM 加 `1500 μs/s` 脉宽变化率硬锁；
   - 连续多包确认找人（防画面边缘一闪而过误刹停面向空白）+ 失联自动恢复搜寻 + 冷却软切入。
2. **安全机制**
   - 跨零点防重吃与冷却期防糊涂重吃；
   - AprilTag 严格白名单 `ID ∈ {0,1,2}` 且最小边长 `≥18px`；
   - 密钥通过环境变量 `MAP_API_KEY` 注入，代码不硬编码任何密钥。

## 四、目录结构

```text
pc_bridge.py                  PC 中继桥：VLM 核验、VoxCPM2 语音缓存、UDP/TCP 转发、黑匣子
action_fsm.py                 TemporalActionFSM：两阶段映射、投票窗口、换对纠偏、放下杯子打卡
blackbox_recorder.py          近 120s 环形视频帧+信号记录与交互式 HTML 回放导出
local_bottle_classifier.py    本地辅助分类逻辑
pineacam_app/                 松果 CAM 端程序
  ├─ main.py                  YOLO11n-Pose 追踪、抬手连拍、AprilTag 识别、MJPEG 推流、触屏切屏
  ├─ tracker_core.py          OneEuroFilter + 双轴追踪器 + UDP 客户端
  ├─ face_ui.py               5 种拟人电子大眼睛渲染
  └─ speaker_srv.py           :8092 WAV 播音与音量控制
rk3568_server/                鲁班猫 2 后端
  ├─ server.py                HTTP :8080、提醒与隐私状态机、打卡联动
  ├─ gimbal.py                SysfsPwmAxis、S 曲线平滑、Slew Guard、位姿持久化
  ├─ pinedose.py              SQLite 计划、防吃错、防重吃、证据墙
  ├─ udp_receiver.py          低延迟 UDP 追踪包接收
  ├─ static/                  主控制台 index.html 与三风格切换台 styles_demo.html
  └─ tests/test_server.py     后端回归单元测试
deploy/                       systemd 开机自启服务配置
tests/                        状态机与触发逻辑离线单元测试
```

## 五、运行与测试

1. 配置环境变量：
   - `MAP_API_KEY`：OpenBMB MAP 平台 API Key（用于 MiniCPM-V 与 VoxCPM2）；
   - 可选 `PINEACAM_HOST`：松果 CAM 局域网 IP。
2. 部署鲁班猫 2：将 `rk3568_server/` 上传到板端，配置 `pinedose-server.service` 开机自启（参考 `deploy/`）。
3. 部署松果 CAM：将 `pineacam_app/` 上传到松果 CAM 应用目录，配置 `pinedose-tracker.service` 与 `pinedose-speaker.service`。
4. 在 PC 启动中继桥：`python pc_bridge.py 0.0.0.0`。
5. 运行测试：
   ```bash
   python -m unittest discover -s rk3568_server/tests -v
   python -m unittest discover -s tests -v
   ```
