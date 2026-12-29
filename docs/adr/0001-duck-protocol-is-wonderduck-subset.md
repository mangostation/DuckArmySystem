# 自研鴨子的協議沿用 WonderDuck 控制接口的子集

3 隻鴨子裡只有 WonderDuck 的接口是現成的，另外兩隻自研鴨子的接口由我們設計。我們決定不另外設計一套更簡單的協議（例如直接收 (vx, vy, ω)、直接回報 (x, y, θ)），而是讓自研鴨子實作 WonderDuck `/control` 協議的最小子集。好處是主控端只要維護一套驅動、一套推算邏輯，模擬鴨子也能同時當自研鴨子的參考實作。代價是自研鴨子也要照 WonderDuck 的規矩來：40 ms 的 input 心跳、啟動流程、搖桿值乘上 `set_speed` 上限。

## 最小子集

依據是 WonderDuck Studio 在目前韌體上的實際協議，不是舊版的 API 接口 PDF（見 [ADR 0003](0003-wonderduck-studio-is-the-protocol-reference.md)）。

- WebSocket `/control`（不帶 query），同時只接受一條連線。每則訊息是一個 JSON 文字幀，以 `type` 區分：
  - 鴨子送出：`lease`（含 `controls`）、`controls`、`status`、`action_result`、`error`
  - 主控端送出：
    - `input`：每 40 ms 一幀，只含 `seq`（嚴格遞增）、`left_x`、`left_y`、`right_x`、`right_y`、`left_trigger`、`right_trigger`、`buttons`、`active`
    - `action`：只含 `name`（`manual_prepare_drive`、`stop`），回 `action_result`（`name`、`accepted`、`reason`）
    - `set_speed`：`linear_speed`、`turn_speed`，成功時回 `controls`
- 收到未知欄位或格式錯誤時回 `{"type":"error","message":...}`。
- `status` 必須提供：`robotd_connected`、`healthy`、`motion_enabled`、`motion_homed`、`rest_phase`、`fallen`、`limp`、`battery_percent`、`current_velocity` [前向 m/s, 側向 m/s, 轉動 rad/s]、`imu_quat` [w, x, y, z]（身體的姿態，z 軸朝上）
- `controls` 必須提供：`human_connected`、`armed`、`human_owner`、`mode`、`linear_speed`、`turn_speed`
- 輸入超過約 150 ms 沒更新，鴨子必須自行歸零停下

`duckarmy/sim/` 裡的模擬鴨子（`firmware="studio"`）就是這個子集的參考實作。

自研鴨子的完整規格（只有行走、坐下／站起、跌倒起身，不能橫移，只有身體 IMU）寫在 [docs/inhouse-duck-api.md](../inhouse-duck-api.md)；模擬鴨子的 `model="inhouse"` 照它實作。

## Consequences

- 自研鴨子的 `imu_quat` 應該裝在身體上，不要像 WonderDuck 那樣可能裝在頭上，這樣推算時不用補償頭部轉動。
- 如果以後要加夾取等技能，就照 WonderDuck 的 `action` 名稱擴充（例如 `ground_pick`），不要另外發明新的訊息。
