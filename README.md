# Duck Army System

這套系統用一個主控端同時控制多隻機器鴨子：發布指令、在 2 m × 2 m 的虛擬地圖上推算每隻鴨子的姿態，並在網頁俯視圖上操作。名詞定義見 [GLOSSARY.md](GLOSSARY.md)，關鍵決策見 [docs/adr/](docs/adr/)，自研鴨子的控制接口規格見 [docs/inhouse-duck-api.md](docs/inhouse-duck-api.md)。

> 協議以 WonderDuck Studio 在目前韌體上的實際行為為準，舊版 API 接口 PDF 只當參考（[ADR 0003](docs/adr/0003-wonderduck-studio-is-the-protocol-reference.md)）。

## 安裝

```bash
python3 -m venv --without-pip .venv
curl -sSfL https://bootstrap.pypa.io/get-pip.py | .venv/bin/python
.venv/bin/pip install -e ".[dev]"
```

## 實機與虛擬鴨子

主控端會幫每隻鴨子內建一隻**虛擬鴨子**（模擬鴨子）。每張卡片右上角都有「實機／虛擬」切換：

- 設定檔有填 `host` 的鴨子才能切到實機；沒填的（例如還在組裝的自研鴨子）只能用虛擬。
- 只有在鴨子停止時才能切換。切換後姿態回到起始姿態，要再按「啟動」才會動。
- 切到虛擬時，主控端會放掉實機那條唯一的控制連線，這時就可以開 Studio。
- 啟動時要用實機還是虛擬，由設定檔的 `source = "real" | "sim"` 決定。

```bash
.venv/bin/python -m duckarmy serve --config config/real.toml  # wd1 實機（可切虛擬），ih1、ih2 虛擬
.venv/bin/python -m duckarmy demo  --config config/sim.toml   # 3 隻都是虛擬，開 http://127.0.0.1:8000
.venv/bin/python -m pytest                                    # 測試
```

模擬鴨子刻意加入打滑和 IMU 漂移，推算結果會和真實位置有落差；加上 `--ideal` 可以關掉。模擬鴨子預設照 Studio 的協議（`--firmware studio`），也是自研鴨子協議的參考實作，見 [ADR 0001](docs/adr/0001-duck-protocol-is-wonderduck-subset.md)；加 `--firmware doc` 則照舊版接口文件。

## 主控台操作

| 操作 | 方式 |
|---|---|
| 啟動（每隻各自確認） | 卡片上的「啟動」 |
| 遙控 | 卡片上的「選為遙控」，再用 `W/S` 前後、`A/D` 左右橫移、`Q/E` 左右轉，放開按鍵就歸零 |
| 全體停止 | 右上角紅色按鈕，或按 `空白鍵`。停止後要再按「啟動」才能再動 |
| 停止選中的鴨子 | `Esc` |
| 姿態校正 | 「回起始姿態」，或按「地圖校正」後在地圖上按下實際位置、拖向鴨子面對的方向 |
| 點位 | 地圖下方按「新增點位」，在地圖上點一下並取名；按住拖曳可設定到達後面對的方向。可改名、刪除，存在設定檔旁的 `waypoints.json`（實機和虛擬共用），重開後還在 |
| 前往點位 | 選「前往的鴨子」後按點位的「前往」：先轉向、邊走邊修正、最後轉到點位的朝向。依推算姿態走，按 `WASD`、`Esc`、停止或全體停止就中斷。結果寫進 `logs/calibration.jsonl` |
| 推算誤差實測 | 選一個測試動作並執行，結束後用捲尺量出實際終點，填入後按「記錄」，結果會寫進 `logs/calibration.jsonl` |

所有收發的訊息都會記在 `logs/session-*.jsonl`（`vision_token` 已遮蔽）。

## 單隻 WonderDuck 的實機測試步驟

> 安全：場地要平坦，不能有台階，旁邊不要有人，現場要有人隨時能把鴨子拿起來。軟體停止不能取代現場停止。

> 鴨子同時只允許一條控制連線：主控端、`probe`、Studio 三者只能開一個。

0. **網路**：目前的做法是讓鴨子連上筆電的 Windows 行動熱點（`192.168.137.x`）。WSL 改成 mirrored 模式也看不到熱點網卡，所以要在 Windows 用系統管理員身分建一條埠轉發，WSL 再連 `127.0.0.1:28081`：
   ```
   netsh interface portproxy add v4tov4 listenaddress=127.0.0.1 listenport=28081 connectaddress=<鴨子 IP> connectport=8081
   ```
   熱點不能保留 IP，鴨子每次開機的 IP 可能不同，所以設定檔用 `mac` 認鴨子：`serve` 啟動時會從 Windows 的鄰居表找出目前的 IP，
   埠轉發還指向舊 IP 就自動更新（Windows 會跳 UAC 視窗，按「是」）。也可以單獨執行：
   `.venv/bin/python -m duckarmy locate --config config/real.toml`（加 `--check` 只檢查不改；`locate --mac <MAC>` 只查 IP）。
1. **只讀檢查**（不送任何指令）：
   ```bash
   .venv/bin/python -m duckarmy probe 127.0.0.1 --port 28081
   ```
   目前的韌體沒有 `/health`，那幾行顯示 404 是正常的。記下 status 的推送頻率，並確認 `current_velocity` 和 `imu_quat` 都有回報。
2. **確認 IMU 裝在頭上還是身上**：Studio 和 `probe` 不能同時連線，所以改成在鴨子休息時執行 `probe --watch`，用手轉動整隻鴨子，再單獨轉頭，看 yaw 是否只跟著身體變。如果轉頭時 yaw 也跟著變，走路時就不要動頭（目前韌體沒有頭部回中的指令）；若還是不可靠，把 `yaw_source` 改成 `"velocity"`。
3. **確認方向**：先關掉所有 Studio 頁面。把鴨子放在 `config/real.toml` 設定的起始姿態上，然後執行：
   ```bash
   .venv/bin/python -m duckarmy serve --config config/real.toml
   ```
   啟動後用 30% 速度輕按 `W`、`A`、`Q`，對照地圖確認方向：前進、往左、逆時針。如果方向相反，就把對應的 `*_stick_sign` 或 `velocity_scale` 改成負號。
4. **量推算誤差**：`前進 1 m` 和 `原地左轉 90°` 各做 3 次。每次開始前先「回起始姿態」，結束後填入實測值。接著用「實測距離 ÷ 推算距離」去修正 `velocity_scale`。
