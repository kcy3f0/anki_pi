# Anki Pi：原審查報告逐項核對與修正版

> 後續修復與驗證結果見 [修復紀錄](repair-notes-2026-09-09.md)。本文件保留修復前的核對結論。

日期：2026-09-09
核對版本：`f8ff3bf07a0ef8366d1dc23f37826a4cc67c06fc`
範圍：使用者提供之報告的 28 項主張；不是所有程式碼的完整安全或功能稽核。

## 結論與證據限制

原報告包含值得修復的問題，但部分描述忽略錯誤處理、外鍵連動刪除、日期邊界與不同輸入路徑的差異。修正後應分成「程式碼可確認的缺陷」「條件性風險」「需要產品規格決定的行為」，不能將 28 項全部視為已重現的 bug。

本文件依目前原始碼、呼叫路徑、Schema、維運腳本及 SQLite 官方文件核對。未讀寫正式 `flashcards.db`，未執行還原、部署或通知。嘗試執行隔離的記憶體資料庫驗證時，`.venv/Scripts/python.exe` 無法啟動；`py -0p` 亦回報沒有已安裝 Python，因此本次沒有成功完成執行期驗證、瀏覽器重現或效能測量。以下「成立」指靜態證據支持，不代表已跑測試。

程式碼位置使用檔案與函式名稱定位；行號可能隨後續修改改變。文內原始碼連結指向核對時的本機工作區。

## 建議優先處理

| 順序 | 項目 | 理由 |
|---|---|---|
| 優先 | #8 刪除牌組提示與實際刪除範圍不符 | 可能刪除使用者以為保留的卡片與歷史；SQL 也會清除其他既有孤立卡片。 |
| 優先 | #26 還原流程、#27 備份路徑 | 涉及資料復原可靠性；發生條件需明確，但不能僅以修改文案處理。 |
| 接續 | #18 靜默截斷 | 部分輸入確實遺失，且正面截斷會影響重複卡片合併。 |
| 接續 | #1、#2、#3 排程與額度邊界 | 現有邏輯會出現考前保護落空、當日不分發、指定範圍無新卡可學；先決定預期排程規則。 |
| 接續 | #9、#10、#11、#14、#24 | 表單修正流程、重複列表與通知內容的具體缺陷。 |
| 後續 | #7、#16、#19、#25 | 狀態暫態、交易邊界與解析容錯。 |
| 測量或規格確認後 | 其餘項目 | 不宜把維護性風險、資料保留政策或未測量的效能直接定為高嚴重度故障。 |

## 逐項核對

### 1. 考前不足一天時，下次複習可能超過考試時間

**判定：成立，但修復策略需確認。**

依據：[FsrcSchedulerImpl.review](C:/Users/kcy3f/anki_pi/schedulers/fsrc_scheduler.py:44)。當 FSRS 的 `adjusted_due >= exam_cutoff`，程式嘗試改成考前一天；若該時間已在過去，就不修改原結果。因此在 `now < exam_cutoff < now + 1 day` 時，超過考試時間的結果可直接保留。原報告「完全失效」應限於此條件，並非每次作答都會排到考後。

建議：明定最後一天是否仍要求再次複習，以及最短間隔。若要強制考前複習，結果應落在目前時間與截止時間之間，另處理時間不足的情境。不能固定減一小時，否則考試剩半小時時又會排到過去。

### 2. 與目前時間同一 UTC 日期的考試不執行分發

**判定：成立；原標題「24 小時內」不正確。**

依據：[ExamSchedulerImpl.distribute](C:/Users/kcy3f/anki_pi/schedulers/exam_scheduler.py:192)。`total_days = (exam_date.date() - now.date()).days`，小於等於零就回傳空計畫。正常時間提供者使用 UTC，考試日期經解析也轉為 UTC，所以不是台灣本地日期或滾動 24 小時的比較。

例如 UTC 09:00 建立 UTC 18:00 的考試會跳過；UTC 23:00 至次日 UTC 01:00 只差兩小時，卻不會因這個條件跳過。跳過分發不等於所有卡片都無法學習：本來已到期的卡片仍可被查出。

建議：定義同日考試的分發規則，以及採用 UTC 日期、當地日曆日或學習日界線。若剩餘時間仍為正，不應僅以整數日期差判定無可用時間。

### 3. 指定牌組的新卡被全域候選集合排除

**判定：行為成立；「低牌組 ID」「永遠」「永久餓死」不精確。**

依據：[ExamSchedulerImpl.get_due_cards](C:/Users/kcy3f/anki_pi/schedulers/exam_scheduler.py:414)。剩餘額度由全域歷史計算，再從全庫依 `next_review, id` 取前 N 張，最後與目前範圍的新卡取交集。

若全域前 N 張都在 A，進入 B 時即使 B 有到期新卡且今日尚有額度，也可能得到零張。排序中的 ID 是卡片 ID，且先比較到期時間；前面的卡片學完後集合會改變。另 `database.get_today_cards` 使用考試優先排序，與這裡的選取策略不同，需要一併確認一致性。

建議：明定額度是「全域今日固定清單」或「全域使用量上限、可任選範圍」。若為後者，應對目前範圍套用剩餘額度；實際作答仍須考慮多頁面並行，不能只靠列表 LIMIT 宣稱嚴格防超額。

### 4. 新增或匯入卡片不觸發既有考試重新分發

**判定：行為成立；是否違反需求待確認。**

依據：[database.add_card / import_csv_data](C:/Users/kcy3f/anki_pi/database.py:200) 與 [CardRepoImpl.add / import_csv](C:/Users/kcy3f/anki_pi/repos/card_repo.py:146)。新卡到期時間設為現在，呼叫路徑沒有重新分發既有考試。設定每日額度時，不代表這批新卡當天全都可學。

建議：若產品要求增量卡片自動分攤，針對新增或新增關聯的卡片安排增量分發；不要每次匯入就無條件重排整個考試，避免擾動既有排程與較早考試的限制。

### 5. 重置進度保留當日新卡用量

**判定：成立；刪除歷史不是唯一合理修法。**

依據：[reset_all_learning_progress](C:/Users/kcy3f/anki_pi/database.py:365) 與 #3 的額度 SQL。卡片狀態重置，但 `revlog` 保留；若今日新卡額度已用盡，重置後仍無新卡額度。若額度未滿或不限量，就不是「無法學任何新卡」。

建議：釐清「重置排程」是否同時重置今日額度，並明示歷史保留方式。可使用重置時間或獨立額度計算邊界，不應為了額度問題直接刪掉全部歷史。

### 6. 一般 API 錯誤不會經原報告所述路徑永久鎖住按鈕

**判定：原報告對目前正常錯誤路徑的結論不成立；存在防禦性改善空間。**

依據：[submitReview](C:/Users/kcy3f/anki_pi/templates/study.html:478) 與 [review_card_api](C:/Users/kcy3f/anki_pi/app.py:541)。非成功 HTTP 狀態會先被轉成例外，`catch` 恢復 `reviewSubmitting` 和按鈕。卡片不存在回 404，參數錯誤回 400；網路拒絕也會到 `catch`。

只有成功 HTTP 狀態帶有 `data.error` 才會到沒有恢復狀態的 `return`。目前後端未見這種回應。可將該分支也改為拋出例外，但不應列為已證實的一般 API 報錯阻斷 bug。

### 7. 最後一張作答後可能短暫顯示完成

**判定：成立，但原報告漏看立即重新查詢。**

依據：[showNextCard](C:/Users/kcy3f/anki_pi/templates/study.html:373) 與 `submitReview`。回應中的 `next_review` 未直接更新 `nextDueAt`，空佇列會先渲染舊狀態。不過隨後立刻呼叫 `fetchCards(true)`，並非只能等 20 秒輪詢。

建議：空佇列先顯示查詢中，待伺服器確認今日無剩餘卡片才顯示完成；或更新符合今日範圍的下一次到期狀態。不能假定 Again 一律十分鐘，也不能將數天後的排程直接當作今日倒數。

### 8. 刪除牌組提示承諾保留卡片，實作卻刪除全庫孤立卡片

**判定：成立，優先修復。**

依據：[首頁確認文字](C:/Users/kcy3f/anki_pi/templates/index.html:205)、[FolderDeckRepoImpl.delete_deck](C:/Users/kcy3f/anki_pi/repos/folder_deck_repo.py:141)。解除關聯後執行 `DELETE FROM cards WHERE id NOT IN (SELECT DISTINCT card_id FROM card_decks)`。

只屬於被刪牌組的卡片會消失，歷史透過外鍵一併刪除；更廣的是，其他原本無牌組的卡片也會被清除。只修改警告文字仍未解決操作範圍過大的問題。

建議：先決定刪牌組是否保留卡片。若要連帶刪卡，只能處理此牌組原先擁有、且刪除後無其他關聯的卡片，並在確認畫面說清楚。

### 9. 新增與匯入驗證失敗後，回傳頁面沒有對應表單

**判定：成立。**

依據：[app.add_card / import_csv](C:/Users/kcy3f/anki_pi/app.py:293) 與 [cards.html](C:/Users/kcy3f/anki_pi/templates/cards.html:1)。失敗時傳入 form 物件，但模板未渲染新增／匯入表單。搜尋和刪除表單仍存在，因此不能說頁面「沒有任何表單」。

影響：使用者看到錯誤訊息，但不能在該回應頁面修改剛送出的資料。建議渲染含有原輸入與欄位錯誤的表單，並自動展開相應區塊。

### 10. CSV 的 ValueError 回應沒有保留輸入

**判定：成立；錯誤例子需限縮。**

依據：[app.import_csv](C:/Users/kcy3f/anki_pi/app.py:407)。捕捉 ValueError 後重新導向，伺服器沒有把原輸入帶到新頁面。超過大小或行數上限可進入這條路徑；部分缺欄資料其實被 repo 跳過，不能概括所有格式錯誤都如此。

建議：失敗時重新渲染含原始 CSV 的表單。瀏覽器返回鍵可能保留內容，但不能依賴它作為應用程式的資料保留機制。

### 11. 編輯表單沒有顯示伺服器欄位驗證錯誤

**判定：成立，限通過瀏覽器後抵達伺服器的驗證失敗。**

依據：[edit_deck](C:/Users/kcy3f/anki_pi/app.py:204)、[edit_card](C:/Users/kcy3f/anki_pi/app.py:349)、[edit_deck.html](C:/Users/kcy3f/anki_pi/templates/edit_deck.html:1)、[edit_card.html](C:/Users/kcy3f/anki_pi/templates/edit_card.html:1)。驗證失敗會重新渲染，但未輸出欄位錯誤。部分空值由瀏覽器 required 檢查先攔截，CSRF 另有全域處理，不宜稱所有失敗都靜默。

建議：欄位下方輸出 `field.errors`，並為選擇牌組等群組提供清楚提示。

### 12. 牌組徽章的新卡數與今日可學數不同

**判定：統計差異成立；是否錯誤取決於標籤語意。**

依據：[list_folders_with_decks](C:/Users/kcy3f/anki_pi/repos/folder_deck_repo.py:21)。新卡數包含所有未學卡片，不限今天到期，也不套用每日額度。它可以是合法的「未學總數」，但不能當成「今天可學數」。

建議：明確區分未學總數與今日可學數；不要僅為數字一致就改變總量統計的意義。

### 13. 路由手動連線的例外路徑缺少明確釋放

**判定：資源管理風險成立；未證實永久洩漏。**

依據：[edit_deck 的連線操作](C:/Users/kcy3f/anki_pi/app.py:207) 及其他同型路由。execute 發生例外時跳過 close；實際回收時機依 runtime 與物件生命週期，不能宣稱每次都永久洩漏。一般連線中斷也不代表 Python 必然在該行被中止。

建議：用 try/finally、closing 或 Flask teardown 管理生命週期，再視需要遷移至 repo。現有 ADR 採漸進遷移，路由使用 facade／舊介面本身不等於立即故障。

### 14. 資料夾範圍列表可能重複同一卡片

**判定：成立；本次未證實現有 /cards UI 會走此範圍。**

依據：[CardRepoImpl.list 的 folder_id 分支](C:/Users/kcy3f/anki_pi/repos/card_repo.py:56)。同卡屬於同資料夾內兩個牌組時，JOIN 產生兩列，COUNT 也重複。現有 `/cards` 路由只接受 deck_id，因此首先是 repo 的 folder scope 缺陷，不能未追蹤呼叫就說所有列表頁都受影響。

建議：使用 DISTINCT 與相應 distinct count，或以 EXISTS 避免重複；驗證分頁總數與資料列一致。

### 15. 新建 Schema 沒有名稱唯一限制

**判定：程式意圖不一致；唯一性規則需確認。**

依據：[schema.py](C:/Users/kcy3f/anki_pi/adapters/schema.py:12) 及 [create_folder / create_deck / update_deck](C:/Users/kcy3f/anki_pi/repos/folder_deck_repo.py:78)。缺少 name UNIQUE，捕捉 IntegrityError 不能據此阻止重名；該例外仍可能由其他約束觸發，不能把整段例外處理稱為死碼。

沒有檢查正式 DB 的歷史索引，不能斷言每個既有部署都沒有唯一索引。若要禁止重名，先決定全域或資料夾內唯一、大小寫規則與既有重名遷移；只做插入前查詢不能取代併發下的資料庫約束。

### 16. 清空資料缺少跨步驟原子性，但日誌會連動刪除

**判定：原子性問題成立；遺漏 revlog / review_requests 而導致 ID 錯接的推論不成立。**

依據：[delete_all_app_data](C:/Users/kcy3f/anki_pi/database.py:379)、[SqliteAdapter.execute](C:/Users/kcy3f/anki_pi/adapters/sqlite_adapter.py:34)、[Schema](C:/Users/kcy3f/anki_pi/adapters/schema.py:75)。正式 adapter 每次 execute 獨立提交，九個步驟中途失敗會留下部分清空的應用資料，不等於 SQLite 檔案物理損毀。

正式連線啟用外鍵；兩張日誌表都以 CASCADE 參照 cards，因此刪 cards 已清除相關日誌。此結論以目前 Schema 為準。建議把整體清除置於單一交易，另確認 settings 是否刻意保留。

### 17. 防重請求記錄沒有時間型保留政策

**判定：成長風險成立；不是所有情況都無限保留。**

依據：[save_review_with_log](C:/Users/kcy3f/anki_pi/repos/card_repo.py:408) 和 Schema。長期保留的卡片會累積請求記錄，但刪卡會連動清除。未量測大小與成長率，不應直接認定已造成樹莓派資源問題。

建議：先決定請求可重試多久，再設計清理與索引。任意刪除超過 24 小時的記錄，會改變舊請求重送的防重保障。

### 18. 輸入截斷依操作不同，並非所有正反面都截成 500 字

**判定：部分成立，需更正範圍。**

依據：[CardRepoImpl.add / update / import_csv](C:/Users/kcy3f/anki_pi/repos/card_repo.py:146)。

| 操作 | 正面 | 背面 |
|---|---|---|
| add | 截至 500 字元 | 此次輸入截至 500 字元；合併後總長仍可能更長 |
| update | 截至 500 字元 | 只有 strip，沒有 500 字元截斷 |
| import_csv | 截至 500 字元 | 只有 strip，沒有 500 字元截斷 |

forms.py 沒有對應 Length 驗證。正面截斷還發生在查找重複之前：兩個前 500 字相同的長正面可能被當成同一卡片合併。

建議：統一各路徑的長度政策，超長時保留輸入並明確報錯；對既有長背面資料保持相容，不能為統一規格再次截短。

### 19. 記憶體與正式 adapter 的交易邊界不同

**判定：成立；無條件 fetchall 本身不足以證明故障。**

依據：[InMemoryAdapter.execute](C:/Users/kcy3f/anki_pi/adapters/memory_adapter.py:18) 對比正式 adapter。記憶體 execute 未明確提交，既有未提交寫入可能被後續 transaction 一起提交或回滾，與正式環境每次 execute 自成交易不同。這可能使測試和正式行為不一致，而不是同一連線必然讀不到未提交資料。

建議：對齊交易契約，增加「execute 寫入後，另一交易失敗不應回滾前次已完成操作」的隔離測試。不要把 DML fetchall 直接描述為必然拋錯。

### 20. 迴圈查詢存在，但尚未量測嚴重程度

**判定：查詢放大成立；「嚴重瓶頸」未驗證。**

依據：[get_today_cards / get_today_summary_stats](C:/Users/kcy3f/anki_pi/database.py:482) 與 [distribute](C:/Users/kcy3f/anki_pi/schedulers/exam_scheduler.py:207)。首頁摘要重複枚舉牌組與考試；分發逐卡查詢最早考試。查詢次數隨資料量增加，但不能僅由 SQL 數量推出數秒卡頓或不可用。

建議：先記錄代表性資料量下的查詢數、總時間和記憶體，再批次聚合。特別保留去重、較早考試優先與每日額度語意。

### 21. 卡片管理頁的分頁上限過大

**判定：成立，屬規模風險。**

依據：[cards_list](C:/Users/kcy3f/anki_pi/app.py:253) 及失敗重繪分支的 `limit = 999999`。常見資料量下近乎一次載入全部卡片，沒有合理的分頁保護。實際流量、延遲與 RAM 消耗未測量。

建議：採合理頁面大小並共用設定，驗證搜尋、牌組篩選與上一頁／下一頁正常。

### 22. repo / scheduler 反向依賴 database facade

**判定：維護性問題成立；不代表 import 當下必然失敗。**

依據：[CardRepoImpl.import_csv](C:/Users/kcy3f/anki_pi/repos/card_repo.py:320)、[ExamSchedulerImpl.import_exams_csv](C:/Users/kcy3f/anki_pi/schedulers/exam_scheduler.py:773)。函式內延遲 import facade 的通知函式或私有 notifier，形成隱性耦合，讓隔離測試與替換通知實作較困難。

建議：透過注入的通知介面或明確回傳事件解耦，並確保成功提交交易後才發送成功通知。避免只為符合層級圖而增加無必要的事件系統。

### 23. 刪除最後關聯後仍保留考試

**判定：行為成立；是否為缺陷取決於產品需求。**

依據：[delete_folder / delete_deck](C:/Users/kcy3f/anki_pi/repos/folder_deck_repo.py:90) 與 Schema。CASCADE 刪除關聯，不會反向刪除 exams 本體。考試因此可能沒有關聯資料，但仍是有效的行程記錄。

建議：可顯示「尚未關聯牌組」並允許重新指定。除非規格明定考試必須依附範圍，否則不應自動刪除行程。

### 24. 複習事件的卡片正面固定為空

**判定：成立。**

依據：[submit_card_review](C:/Users/kcy3f/anki_pi/database.py:343) 和 [CardState](C:/Users/kcy3f/anki_pi/domain/models.py:11)。CardState 沒有 front，hasattr 分支傳空字串；上方已取得含 front 的 card_row 卻未使用。

建議：使用 card_row.front。缺陷存在於事件內容；使用者能否在 Discord 看到則取決於是否啟用通知，不應說所有部署都正在發出空白通知。

### 25. 多個點號的日期字串可能使解析函式拋出 ValueError

**判定：函式缺陷成立；任意輸入必然造成 HTTP 500 未證實。**

依據：[SystemTimeProvider.parse_iso](C:/Users/kcy3f/anki_pi/domain/time_provider.py:41)。`base, micro = text.split('.')` 在格式解析的 try 區塊之前，多於一個點號可使解包失敗。

建議：將前處理與時區解析納入一致的無效輸入政策，按契約回傳 None 或明確錯誤。只改成 split('.', 1) 不能證明整個解析器已健全。HTTP 結果還需逐一確認呼叫端的例外處理，不應從工具函式直接推定所有路由 500。

### 26. 還原腳本直接覆蓋資料庫，未確保停止使用及配套檔案一致

**判定：有明確資料安全風險；不是每次執行必然損毀。**

依據：[restore.sh](C:/Users/kcy3f/anki_pi/restore.sh:72)、[restore.ps1](C:/Users/kcy3f/anki_pi/restore.ps1:59) 與啟用 WAL 的 Schema。腳本沒有先確保所有資料庫連線關閉，就用 cp / Copy-Item 替換主檔。Windows 還原前的保險備份也直接複製主檔。兩支還原腳本另都固定使用 flashcards.db，未對齊自訂資料庫路徑。

SQLite 官方指出，資料庫與日誌不配對、使用中檔案被替換，以及遺失需要復原的日誌都可能造成問題。不能簡化為「WAL 存在就必然壞庫」，也不能在連線仍開啟時直接刪除 WAL 當作修復。[SQLite：How To Corrupt An SQLite Database File](https://www.sqlite.org/howtocorrupt.html)、[SQLite：Write-Ahead Logging](https://www.sqlite.org/wal.html)。

建議流程：確認正確資料庫路徑與備份有效性；停止服務並排除其他使用者；以 SQLite 支援方式保留可復原的現況；在無活動連線下協調替換主檔與舊配套檔，避免新舊混用；驗證完整性後再啟動。舊 WAL 的移除或封存必須以原資料已妥善保存、且替換的是完整獨立備份為前提。

### 27. 更新腳本未讀取只寫在 .env 的 DATABASE_PATH

**判定：成立，取決於設定來源。**

依據：[update.sh](C:/Users/kcy3f/anki_pi/update.sh:27)、[update.ps1](C:/Users/kcy3f/anki_pi/update.ps1:15)、[config.py](C:/Users/kcy3f/anki_pi/config.py:5)。應用程式會載入 .env；更新腳本只看程序環境變數或預設值。只在 .env 設定自訂路徑時，可能備份錯誤的既有預設 DB 或跳過真正 DB。若環境已匯出正確路徑，則不會因這個差異失敗。

目前更新腳本已呼叫 scripts/sqlite_backup.py，而非直接複製 DB。建議共用路徑解析邏輯並明示實際來源；不要用不相容的 shell source 粗略取代 dotenv 解析。

### 28. venv 與 .venv 命名不一致

**判定：文件及維運一致性問題；不是已證實的更新失敗。**

依據：[install.sh](C:/Users/kcy3f/anki_pi/install.sh:35)、[install.ps1](C:/Users/kcy3f/anki_pi/install.ps1:29) 與更新腳本。安裝建立 venv，更新支援兩者並優先 .venv。因此單獨以 venv 安裝可正常被更新腳本找到；若兩者並存，更新所選環境可能與服務執行的 venv 不同。

建議：統一環境選取規則，使更新實際作用於服務使用的環境；保留既有部署相容性。文件標準化本身不要求一律搬移成 .venv。

## 後續驗證清單（本次未執行）

1. 刪除牌組：專屬卡、多牌組共享卡、其他孤立卡並存，驗證只影響規格允許的集合，並檢查提示與歷史資料。
2. 排程：固定 UTC 時間，覆蓋同日、跨日但小於 24 小時、截止前半小時及已過期；驗證下一次複習政策。
3. 額度：兩個牌組、不同到期時間、已使用部分額度、考試／一般入口，以及多頁面情境。
4. 表單與前端：驗證失敗保留輸入；400／404／500／斷線恢復按鈕；最後一張後查詢期間不提前宣告完成。
5. 資料一致性：folder scope 去重及總數、500／501 字邊界、長正面同前綴、防重表 cascade、整體清除中途失敗的回滾。
6. adapter：同一套交易契約測試在記憶體與暫存檔 SQLite 執行；不使用正式資料庫。
7. 維運：只用測試資料庫與測試程序，驗證自訂路徑、WAL 活動時拒絕不安全覆蓋、備份有效性、還原後完整性，以及實際服務 Python 的選取。
8. 效能：記錄代表性牌組／卡片數量下的查詢次數、延遲與記憶體；取得數據後才定義效能嚴重程度。

本次交付僅修正審查結論，未修改應用程式、排程規則或資料。
