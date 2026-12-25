# local_ci：公司本地 CI（P0）

在獨立的 Hyper-V 虛擬機裡，用 [act](https://github.com/nektos/act) 執行目標 repo 現有的 GitHub workflow。
目前完成：建立虛擬機並檢查隔離（T0）、測試用映像（T1）、手動執行單一 PR（T2，`python3 -m gsci run`）、自動觸發（T4，安裝後預設不啟用）、暫停、清理與重建（T5）。不會回報到 GitHub。

這個 repo 是公開的。內網位址等實際值只能寫在 `vm/config.local.psd1`（不進版控）。

## 建立虛擬機

需要 Windows 11 專業版。標「管理員」的步驟要在以系統管理員身分開啟的 PowerShell 執行。

| 順序 | 指令（在 `local_ci/vm`） | 權限 | 說明 |
|---|---|---|---|
| 1 | `.\00-baseline.ps1` | 一般 | 記錄重開機前的狀態，只讀取 |
| 2 | `.\10-fetch.ps1` | 一般 | 下載映像（約 846 MB）與 act（約 8 MB），驗證雜湊後轉檔 |
| 3 | `.\20-enable-hyperv.ps1` | 管理員 | 啟用 Hyper-V，不會自動重開機 |
| 4 | 自行重開機 | | |
| 5 | `.\00-baseline.ps1 -Compare` | 一般 | 列出重開機後少了什麼 |
| 6 | `.\30-create-vm.ps1` | 管理員 | 建立虛擬機、NAT 與封鎖規則 |
| 7 | `.\40-verify.ps1` | 一般 | 隔離檢查，全部通過才能往下做 |
| 8 | `.\50-build-image.ps1` | 一般 | 在虛擬機內建立測試用映像與唯讀工具快取，並存一份到主機供重建使用 |

第 7 步前，先在 `config.local.psd1` 填一個以上目前有回應的內網服務：

```powershell
@{ BlockedTargets = @('<內網位址>:<埠>') }
```

**任一步失敗就停下來回報，不要反覆重試或放寬檢查。**

## 自動觸發

`.\60-install-dispatcher.ps1` 把程式與 systemd 服務裝進虛擬機，可重複執行；不會啟用服務，也不會覆蓋既有的設定與 token。要先在 `config.local.psd1` 填 `Repo` 與 `BlockedTargets`。

- **服務** `gsci-dispatcher`（帳號 `ci-ctl`）：每 60 秒讀 open PR、比對 paths、排隊與取消。PR 程式碼只由 `ci-run` 的固定程式 `/opt/gsci/bin/gsci-exec` 執行。
- **token**：放在虛擬機的 `/home/ci-ctl/github-token`，擁有者 `ci-ctl`、權限 0600，只需要 Contents 與 Pull requests 的唯讀權限。
- **第一次啟用**：現有的 PR 只登記、不執行，之後有更新才跑。
- **啟動探測**：隔離或資源上限有一項不符就不接工作，原因寫在事件 log。
- **資料**：佇列與事件 log 在 `/var/lib/gsci`；監控用的佇列狀態是 `/var/lib/gsci/public/queue.json`；每次執行的事件檔在 `~ci-run/gs-ci/events/<日期>/`。

### 日常管理

在虛擬機內執行，例如 `ssh … ciadm@<GuestIp> local-ci status`：

- `local-ci status`：是否暫停、排隊與執行數、磁碟剩餘百分比、最近 10 筆結果。
- `local-ci pause`／`local-ci resume`：停止／恢復接新工作。執行中的會跑完；重開機後仍維持暫停。

磁碟每天清理一次：容器輸出留 14 天，事件檔與事件 log 30 天，結果 90 天。剩餘低於 10% 時立刻清理，不夠就不接新工作。

### 重建虛擬機

- `.\80-rebuild.ps1`：換成全新的系統磁碟，搬回佇列、token、結果與 log，並重做全部隔離檢查。過程中會停止接工作。
  - 換磁碟前失敗會恢復原狀；換磁碟後失敗會換回舊磁碟並維持暫停。紀錄在 `<Root>\logs`。
  - 測試映像用主機上存好的同一份（`55-save-image.ps1`），不重新建立，工具版本不變。
  - 剛換下來的舊磁碟會留到下一次重建成功。
- `.\85-schedule-rebuild.ps1`：排定每週日 05:00 執行，加 `-Remove` 取消。自動觸發服務沒有啟用時會略過。

以上都不需要管理員權限，但帳號要在 Hyper-V Administrators 群組。

## 移除

`.\90-remove-vm.ps1 -Yes`（管理員）會刪除虛擬機、磁碟、交換器、NAT 與防火牆規則。
下載檔、金鑰與 Hyper-V 功能會保留。

## 隔離方式

- 內網封鎖有兩層：虛擬機內的 nftables，以及 Hyper-V 虛擬交換器規則。後者由主機執行，虛擬機內改不掉。
- 虛擬機不能主動連到主機；容器也連不到虛擬機自己的位址；只有主機能用 SSH 連進虛擬機。
- PR 程式碼由 `ci-run` 帳號以 rootless Docker 執行；token 放在 `ci-ctl`，`ci-run` 讀不到。
- `act` 的工具快取由 root 擁有並以唯讀掛載，PR 之間不會互相影響。

## 已知限制

- 若 PR 程式逃出容器，可能以 `ci-run` 身分留在虛擬機裡影響後續結果，最長到下一次重建為止。
- 沙盒內沒有 docker。需要 docker 的測試會自行略過，卻仍顯示通過；改到相關設定的 PR 要另外驗證。
