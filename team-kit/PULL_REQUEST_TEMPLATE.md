<!-- 複製到你們 repo 的 .github/PULL_REQUEST_TEMPLATE.md -->
## 這個 PR 做了什麼
<!-- 對應哪一張 issue：Closes #  -->

## score.py 前後（開發集）
| | 改之前（main） | 改之後 |
|---|---|---|
| 總分 | | |
| 正確／錯／編造／漏掉 | | |
| 追問 recall／precision | | |
| 平均延遲 | | |

<!-- 哪幾格變好、哪幾格變壞？為什麼？ -->

## 檢查
- [ ] `check_contract.py --phase 2` 通過
- [ ] 改了提示詞 → 重錄了 `llm_cache.jsonl`（`--cache record`）
- [ ] 沒有 commit 金鑰、`.env`
- [ ] 改到 `core/types.py` → 全組都同意了
