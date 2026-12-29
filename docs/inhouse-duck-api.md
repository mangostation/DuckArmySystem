# 自研鴨子控制接口規格 v1.0

這份規格寫給要在自研鴨子上實作控制服務的人。主控端（Duck Army System）會照這份規格連線、下指令、讀狀態。只要實機照這裡實作，主控端不用改程式就能控制它。

- 規格版本：1.0（2026-12-28）
- 協議依據：WonderDuck Studio 在目前韌體上使用的 `/control` 協議，取其子集，再加上自研鴨子專用的欄位（見 [ADR 0001](adr/0001-duck-protocol-is-wonderduck-subset.md)、[ADR 0003](adr/0003-wonderduck-studio-is-the-protocol-reference.md)）。
- 參考實作：專案裡的模擬鴨子 `duckarmy/sim/sim_duck.py`。

## 1 功能範圍

自研鴨子只有三個功能：

| 功能 | 說明 | 怎麼觸發 |
|---|---|---|
| 行走 | 前進／後退、原地左轉／右轉，**不能橫移** | 連續送 `input`（WASD 對應的搖桿值） |
| 坐下／站起 | 站著時坐下，坐著時站起來 | `action`：`sit_toggle` |
| 跌倒後起身 | 偵測到跌倒後，自己爬起來 | `action`：`stand_up` |

另外還有兩個主控端必須用到的動作：

- `manual_prepare_drive`：讓鴨子進入可行走狀態（相當於「啟動」）。
- `stop`：立刻停止行走。

鴨子身上只有一個**身體 IMU**，沒有輪速、足端或距離感測器。

## 2 座標與單位

- 身體座標：x 朝前、y 朝左、z 朝上（右手座標系）。
- 角度：弧度。轉動速度以**逆時針（往左轉）為正**。
- 速度：m/s 和 rad/s。
- 四元數順序：`[w, x, y, z]`。

## 3 連線

| 項目 | 規定 |
|---|---|
| 網路 | 跟主控端在同一個區網，IP 固定（或由 DHCP 保留） |
| 位址 | `ws://<鴨子 IP>:8081/control`，網址不帶 query 參數 |
| 格式 | 每則訊息是一個 UTF-8 JSON 文字幀，用 `type` 欄位區分種類 |
| 連線數 | **同一時間只接受一條連線**。已有連線時，新的連線先收到一則 `error` 訊息，然後被關閉 |
| 心跳 | 建議每 500 ms 送一次 WebSocket Ping。超過約 5 秒沒收到 Pong，就把連線當作已中斷 |
| HTTP | 不需要提供（主控端不會呼叫 `/health`） |

錯誤訊息的格式：

```json
{"type":"error","message":"已有其他控制端連線，請先關閉後再試"}
```

**一連上就要依序送出**：`lease` 一則，接著立刻送一則 `status`，之後以 20 Hz 持續推送 `status`。`controls` 有變化時再推送。

## 4 鴨子送給主控端的訊息

### 4.1 `lease`：連線初始化

連線建立後立刻送出一次。

```json
{
  "type": "lease",
  "controls": {"mode":"drive","human_connected":true,"armed":false,"human_owner":"web",
               "linear_speed":0.10,"turn_speed":0.30},
  "limits": {"max_linear_speed":0.20,"max_turn_speed":1.00},
  "model": "inhouse",
  "firmware_version": "1.0.0"
}
```

| 欄位 | 必填 | 說明 |
|---|---|---|
| `controls` | 是 | 跟 4.2 節相同的控制狀態 |
| `limits` | 是 | 這隻鴨子能接受的速度上限，`set_speed` 不能超過這兩個值 |
| `model` | 是 | 固定填 `"inhouse"` |
| `firmware_version` | 是 | 韌體版本字串，方便對照紀錄 |

### 4.2 `controls`：控制狀態

內容有任何變化時推送（例如 `armed` 變了、`set_speed` 成功了）：

```json
{"type":"controls","controls":{"mode":"drive","human_connected":true,"armed":true,
 "human_owner":"web","linear_speed":0.10,"turn_speed":0.30}}
```

| 欄位 | 型別 | 說明 |
|---|---|---|
| `mode` | string | 固定為 `"drive"` |
| `human_connected` | bool | 有連線時為 `true` |
| `armed` | bool | 最近 150 ms 內收到過有效的 `input`，而且該幀的 `active` 為 `true`（見 5.1 節） |
| `human_owner` | string | 有連線時固定為 `"web"` |
| `linear_speed` | number | 目前的前進速度上限（m/s），也就是搖桿推到底時的速度 |
| `turn_speed` | number | 目前的轉動速度上限（rad/s） |

### 4.3 `status`：裝置狀態（20 Hz）

```json
{
  "type": "status",
  "status": {
    "posture": "standing",
    "robotd_connected": true, "healthy": true,
    "motion_enabled": true, "motion_homed": true, "rest_phase": "idle",
    "fallen": false, "limp": false,
    "current_velocity": [0.10, 0.0, -0.25],
    "imu_quat": [0.995, 0.010, -0.005, 0.099],
    "imu_gyro": [0.01, -0.02, -0.25],
    "skills": ["sit_toggle", "stand_up"],
    "battery_volts": 7.6
  }
}
```

**必填欄位**

| 欄位 | 型別 | 說明 |
|---|---|---|
| `posture` | string | 目前的姿勢，見第 6 節 |
| `robotd_connected` | bool | 馬達控制器通訊正常時為 `true` |
| `healthy` | bool | 沒有任何故障時為 `true`。故障時為 `false`，並填寫 `health_reason`（例如「馬達 3 過熱」「IMU 無資料」） |
| `motion_enabled` | bool | 馬達已上力時為 `true` |
| `motion_homed` | bool | 只在 `posture == "standing"` 時為 `true`，也就是可以行走 |
| `rest_phase` | string | 固定為 `"idle"`（自研鴨子沒有休息流程） |
| `fallen` | bool | `posture` 為 `fallen` 或 `getting_up` 時為 `true` |
| `limp` | bool | 馬達沒上力時為 `true`（也就是 `motion_enabled` 的相反） |
| `current_velocity` | number[3] | `[前進 m/s, 側向 m/s, 轉動 rad/s]`，見 4.4 節。**側向固定為 `0`** |
| `imu_quat` | number[4] | 身體 IMU 的姿態四元數 `[w,x,y,z]`，見 4.5 節 |
| `skills` | string[] | 固定為 `["sit_toggle","stand_up"]` |

**選填欄位**：量得到才送；量不到就**整個欄位不要送**，不要填 `0` 或 `null`。

| 欄位 | 型別 | 說明 |
|---|---|---|
| `health_reason` | string | `healthy` 為 `false` 時必填 |
| `imu_gyro` | number[3] | 身體角速度（rad/s），軸向同身體座標 |
| `battery_volts` | number | 電池電壓（V） |
| `battery_percent` | number | 估算電量（0–100） |

### 4.4 `current_velocity` 的意思

鴨子沒有輪速或足端感測器，所以這裡回報的是**步態控制器實際執行中的身體速度目標**，也就是搖桿指令經過速度上限、加減速限制之後，正在送給步態的那個值。它不是指令原值。主控端用它來推算位置：鴨子開始加速或正在減速時，這個值也要跟著變化，不能直接跳到指令值。

- 站著不動、坐著、跌倒、起身中：必須是 `[0, 0, 0]`。
- 第三項的正負號：**逆時針（往左轉）為正**。

### 4.5 `imu_quat` 的意思

四元數代表「身體座標相對於一個 z 軸朝上的固定世界座標」的旋轉：

- 鴨子平放站好時，它的身體 z 軸要朝上。如果 IMU 的安裝方向跟身體座標不同，**請在韌體裡先轉換好再送**。
- 世界座標的 yaw 起點可以是任意值（例如開機時的朝向），主控端會在起始姿態自動對齊。但開機之後 yaw 要連續，不能歸零或跳動。
- 原地往左轉時，從四元數算出的 yaw 必須增加。

### 4.6 `action_result`：動作回應

每收到一則 `action`，就回一則 `action_result`：

```json
{"type":"action_result","name":"sit_toggle","accepted":true,"reason":null}
```

```json
{"type":"action_result","name":"stand_up","accepted":false,"reason":"沒有跌倒，不需要起身"}
```

- `accepted: true` 只代表「已經開始執行」，不代表動作完成。動作的進度和結果看 `status.posture`。
- `reason` 是給人看的說明文字，成功時可以是 `null`。

## 5 主控端送給鴨子的訊息

所有請求都**不能帶規格以外的欄位**。收到未知欄位、型別錯誤或數值超出範圍時，回一則 `error`，並**丟棄整則訊息**。

### 5.1 `input`：搖桿輸入（每 40 ms 一幀）

```json
{"type":"input","seq":1024,"left_x":0,"left_y":0.5,"right_x":-0.3,"right_y":0,
 "left_trigger":0,"right_trigger":0,"buttons":[],"active":true}
```

| 欄位 | 型別 | 說明 |
|---|---|---|
| `seq` | 非負整數 | 同一條連線內嚴格遞增。比上一幀小或相等的直接丟棄，不算有效輸入 |
| `left_y` | number，[-1, 1] | 前進／後退。`> 0` 前進（W），`< 0` 後退（S） |
| `right_x` | number，[-1, 1] | 轉向。**`> 0` 往右轉（D），`< 0` 往左轉（A）** |
| `left_x`、`right_y` | number，[-1, 1] | 必填但**忽略**（不能橫移） |
| `left_trigger`、`right_trigger` | number，[0, 1] | 必填但忽略 |
| `buttons` | string[] | 必填但忽略（主控端一律送 `[]`） |
| `active` | bool | `false` 代表主控端暫停控制，這時要當作歸零輸入處理 |

換算成步態目標的方式：

```
目標前進速度 = left_y  × controls.linear_speed     （m/s）
目標轉動速度 = -right_x × controls.turn_speed      （rad/s，逆時針為正）
```

規則：

- 只有在 `posture == "standing"` 而且 `motion_enabled` 為 `true` 時才行走。其他狀態下收到的非零輸入一律忽略，但 `armed` 照常更新。
- **看門狗**：超過 150 ms 沒收到有效的 `input`，就把目標速度歸零並停下，同時把 `armed` 改成 `false`。
- 連線一中斷，就把目標速度歸零。鴨子保持站立，不要自己坐下或卸力。
- 主控端不會送單次的位移指令，行走完全靠連續輸入維持。

### 5.2 `action`：動作請求

```json
{"type":"action","name":"sit_toggle"}
```

只有 `type` 和 `name` 兩個欄位，**不帶 `request_id`**。同一時間只會有一個動作在等回應。

| `name` | 作用 | 會拒絕的情況（`accepted:false`） |
|---|---|---|
| `manual_prepare_drive` | 讓鴨子進入可行走狀態：馬達上力；坐著的話就站起來；已經站著就直接回 `accepted:true` | `armed` 為 `false`、`healthy` 為 `false`、跌倒中、正在變換姿勢 |
| `stop` | 立刻把行走目標歸零並停下，**保持站立**。不會收回控制，也不會卸力 | 永遠接受 |
| `sit_toggle` | 站著就坐下，坐著就站起來 | 跌倒中、正在變換姿勢、還在走或還在減速（`current_velocity` 任一項的絕對值大於 0.01）、馬達沒上力 |
| `stand_up` | 跌倒後起身，完成後回到 `standing` | 沒有跌倒、正在起身、馬達沒上力 |

收到不認識的 `name` 時，回 `accepted:false`，`reason` 寫「不支援 <name>」。

### 5.3 `set_speed`：設定速度上限

```json
{"type":"set_speed","linear_speed":0.10,"turn_speed":0.30}
```

- 兩個欄位都必填，範圍分別是 `[0, limits.max_linear_speed]` 和 `[0, limits.max_turn_speed]`。
- 成功時推送更新後的 `controls`；超出範圍時回 `error`，並保留原本的設定。
- 設定速度上限不會讓鴨子動起來。

## 6 姿勢狀態機

`status.posture` 的可能值：

| `posture` | 說明 | 可以行走 |
|---|---|---|
| `limp` | 馬達沒上力（例如剛開機） | 否 |
| `sitting` | 坐著 | 否 |
| `standing_up` | 正在從坐姿站起 | 否 |
| `standing` | 站著 | **是** |
| `sitting_down` | 正在坐下 | 否 |
| `fallen` | 跌倒了 | 否 |
| `getting_up` | 正在從跌倒狀態起身 | 否 |

```
           manual_prepare_drive
  limp ───────────────────────────► standing_up ──► standing ◄──────────────┐
                                        ▲              │  ▲                 │
                         sit_toggle     │   sit_toggle │  │                 │
  sitting ──────────────────────────────┘              ▼  │                 │
     ▲                                          sitting_down                │
     └──────────────────────────────────────────────┘                       │
                                                                            │
  （任何姿勢）── 偵測到跌倒 ──► fallen ── stand_up ──► getting_up ── 成功 ──┘
                                  ▲                        │
                                  └──────── 失敗 ──────────┘
```

- `manual_prepare_drive` 對 `limp` 和 `sitting` 都有效，結果都是站起來。
- **跌倒偵測**：用身體 IMU 判斷，身體 z 軸跟垂直方向的夾角超過 60°，而且持續 0.3 秒以上，就判定為跌倒。門檻值可以依實機調整。
- 一偵測到跌倒，就停止步態、把目標速度歸零，並把 `posture` 設成 `fallen`。
- 起身失敗時回到 `fallen`。這時 `healthy` 維持 `true`，由操作者決定要不要再試。
- 每次變換姿勢都要在 5 秒內完成。超過 5 秒就停在目前的安全姿勢，並把 `healthy` 設成 `false`、填寫 `health_reason`。

## 7 一次完整的操作流程

```
主控端                                     鴨子
  │ ── WebSocket 連線 /control ─────────────► │
  │ ◄──────────────────── lease、status ───── │  posture: sitting
  │ ── input（全部歸零），每 40 ms 一幀 ────► │
  │ ◄──────────── controls（armed: true）──── │
  │ ── action manual_prepare_drive ─────────► │
  │ ◄──── action_result（accepted: true）──── │  posture: standing_up
  │ ◄─────────────────────────── status ──── │  posture: standing，motion_homed: true
  │ ── set_speed 0.10 / 0.30 ───────────────► │
  │ ◄───────────────────────── controls ──── │
  │ ── input（left_y: 0.6，按著 W）─────────► │  前進，current_velocity 逐漸上升
  │ ── input（全部歸零，放開按鍵）──────────► │  減速到 0
  │ ── action stop ─────────────────────────► │
  │ ◄──── action_result（accepted: true）──── │
  │ ── action sit_toggle ───────────────────► │  posture: sitting_down → sitting
```

## 8 安全要求

1. 看門狗（5.1 節）必須在韌體裡實作，不能依賴主控端。
2. 連線中斷、跌倒、`stop` 都要讓目標速度**立刻**歸零（加減速限制只用在正常行走）。
3. 主控端不會讓鴨子自動卸力。如果韌體因為故障而卸力，要回報 `limp: true`、`healthy: false`，並填寫 `health_reason`。
4. 現場必須有實體的緊急停止方式（電源開關或讓人能直接拿起來）。軟體停止依賴網路，不能取代現場停止。

## 9 驗收方式

1. **只讀檢查**（不送任何指令）：
   ```bash
   .venv/bin/python -m duckarmy probe <鴨子 IP> --port 8081
   ```
   確認收到 `lease`、`status` 約 20 Hz，而且必填欄位都有。（自研鴨子沒有 HTTP 接口，最前面那幾行 GET 失敗是正常的。）
2. **接上主控端**：在 `config/real.toml` 的 `ih1` 填入 `host`，執行 `serve`，在主控台把 ih1 切成「實機」，然後檢查以下各項：
   - 按「啟動」後鴨子會站起來，卡片顯示「可運動」。
   - 按住 W 往前走，按住 S 往後走，放開按鍵就停。
   - 按住 A 往左轉時，地圖上的鴨子要逆時針轉；按住 D 往右轉。
   - 按「停止」後鴨子停下，而且繼續保持站立。
   - 把主控端關掉，鴨子要在 150 ms 內停下。
3. **姿勢**：在 `standing` 和 `sitting` 之下分別送 `sit_toggle`，確認會坐下、會站起。把鴨子放倒，確認 `posture` 變成 `fallen`，再送 `stand_up` 確認能起身。
4. **推算誤差**：用主控台的測試動作「前進 1 m」和「原地左轉 90°」各做 3 次，用捲尺量實際終點並記錄。
