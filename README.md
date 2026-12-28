# Duck Army System

這套系統用一個主控端同時控制多隻機器鴨子：發布指令、在 2 m × 2 m 的虛擬地圖上推算每隻鴨子的姿態，並在網頁俯視圖上操作。名詞定義見 [GLOSSARY.md](GLOSSARY.md)，關鍵決策見 [docs/adr/](docs/adr/)。

## 安裝

```bash
python3 -m venv --without-pip .venv
curl -sSfL https://bootstrap.pypa.io/get-pip.py | .venv/bin/python
.venv/bin/pip install -e ".[dev]"
```

## 不接實機：3 隻模擬鴨子

```bash
.venv/bin/python -m duckarmy demo --config config/sim.toml   # 開 http://127.0.0.1:8000
.venv/bin/python -m pytest                                   # 測試
```

模擬鴨子刻意加入打滑和 IMU 漂移，推算結果會和真實位置有落差；加上 `--ideal` 可以關掉。模擬鴨子也是自研鴨子協議的參考實作，見 [ADR 0001](docs/adr/0001-duck-protocol-is-wonderduck-subset.md)。

## 主控台操作

| 操作 | 方式 |
|---|---|
| 啟動（每隻各自確認） | 卡片上的「啟動」 |
| 遙控 | 卡片上的「選為遙控」，再用 `W/S` 前後、`A/D` 左右橫移、`Q/E` 左右轉，放開按鍵就歸零 |
| 全體停止 | 右上角紅色按鈕，或按 `空白鍵` |
| 停止選中的鴨子 | `Esc` |
| 姿態校正 | 「回起始姿態」，或按「地圖校正」後在地圖上按下實際位置、拖向鴨子面對的方向 |
| 推算誤差實測 | 選一個測試動作並執行，結束後用捲尺量出實際終點，填入後按「記錄」，結果會寫進 `logs/calibration.jsonl` |

所有收發的訊息都會記在 `logs/session-*.jsonl`（`vision_token` 已遮蔽）。

## 單隻 WonderDuck 的實機測試步驟

> 安全：場地要平坦，不能有台階，旁邊不要有人，現場要有人隨時能把鴨子拿起來。軟體停止不能取代現場停止。

0. **網路**：WSL2 預設的 NAT 網路連不到 `192.168.149.1`。可以在 Windows 那邊直接跑這套程式，或者在 `%UserProfile%\.wslconfig` 加入 `[wsl2]` 和 `networkingMode=mirrored`，再執行 `wsl --shutdown` 重啟 WSL。
1. **只讀檢查**（不送任何指令）：
   ```bash
   .venv/bin/python -m duckarmy probe 192.168.149.1
   ```
   記下 status 的推送頻率，並確認 `current_velocity` 和 `imu_quat` 都有回報。
2. **確認 IMU 裝在頭上還是身上**：執行 `probe 192.168.149.1 --watch`，同時用 Studio 只轉動頭部。如果 yaw 跟著變，四元數就來自頭部；這時保持 `center_head_on_arm = true`，走路時也不要動頭。若還是不可靠，就把 `yaw_source` 改成 `"velocity"`。
3. **確認方向**：先關掉 Studio 的控制（同一時間只能有一個控制來源）。把鴨子放在 `config/real.toml` 設定的起始姿態上，然後執行：
   ```bash
   .venv/bin/python -m duckarmy serve --config config/real.toml
   ```
   啟動後用 30% 速度輕按 `W`、`A`、`Q`，對照地圖確認方向：前進、往左、逆時針。如果方向相反，就把對應的 `*_stick_sign` 或 `velocity_scale` 改成負號。
4. **量推算誤差**：`前進 1 m` 和 `原地左轉 90°` 各做 3 次。每次開始前先「回起始姿態」，結束後填入實測值。接著用「實測距離 ÷ 推算距離」去修正 `velocity_scale`。
