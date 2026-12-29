# 以 WonderDuck Studio 的實際行為作為協議依據，而不是 API 接口 PDF

手上這台 WonderDuck 的韌體比《WonderDuck API 接口》（文件版本 1.4，對應韌體 v0.1.5／控制服務 0.2.0）還新，兩者的協議已經不一致。我們決定以鴨子內建的 WonderDuck Studio（`http://<鴨子>:8081/` 的 `controls.js`）實際送出的訊息和判斷邏輯為準，PDF 只當作參考。原因是 Studio 跟韌體一起發佈，一定跟實機一致；PDF 則已經過期，照著做會被實機拒絕。程式用設定檔的 `firmware = "studio"`（預設）來表示這個協議，舊文件的協議保留為 `firmware = "doc"`。

## 實機和 Studio 的做法（2026-12-28 實測）

| 項目 | 舊 API 文件 | 目前韌體／Studio |
|---|---|---|
| 健康檢查 | `GET /health`、`/capabilities` | 不存在（404）；8081 埠是 Studio 網頁加 `/control` |
| 連線網址 | `/control?client=app`，可以多條 | `/control`，**同時只允許一條**，第二條會收到「已有其他网页正在控制」後被關閉 |
| `input` | 可帶 `head_stick`、`mouth_held` | 只收 9 個必填欄位，多帶欄位整幀拒收 |
| `action` | 可帶 `request_id` | 只收 `name`，回應的 `action_result` 用 `name` 對應，所以同時只送一個 |
| 技能、頭部 | 有 `center_head` 等動作名稱 | `action.name` 只能是固定清單（`init`、`manual_prepare_drive`、`a`、`b`、`x`、`y`、`lb`、`rb`、`stop`…）；技能要送按鍵名，對應寫在 `controls.bindings`（例如 `a` → `sit_toggle`）。送錯名稱會回 `error`，不會回 `action_result` |
| 控制權 | `control_owned`、`control_owner` | 只有 `human_owner`（`web`／`gamepad`／null），除了 `gamepad` 都可控制 |
| `stop` 之後 | 結束控制意圖，要重新啟動 | 只停止目前動作，之後送非零輸入就會繼續走 |
| 速度上限 | 0.30 m/s | 0.40 m/s |

## Consequences

- 每加一個新功能（顏色追蹤、`ground_pick` 等），都要先讀 Studio 的 `controls.js`，確認訊息格式和回應，再實作；不能直接照 PDF。
- 因為新韌體的 `stop` 不會收回控制，主控端自己加了「停止鎖」：停止、剛連線、斷線之後，鎖住非零輸入，直到操作者再按一次啟動。
- 同時只能有一條控制連線，所以主控端、只讀檢查工具（`probe`）、Studio 三者只能擇一使用。
- 自研鴨子同樣照 `studio` 協議實作（見 ADR 0001），模擬鴨子的 `firmware="studio"` 就是參考實作。
