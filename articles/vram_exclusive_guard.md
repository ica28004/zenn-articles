---
title: "単一GPUのVRAM競合を409 Conflictで防ぐ最小排他ガード実装と検証ログ"
emoji: "🛡️"
type: "tech"
topics: ["python", "fastapi", "gpu", "pytest", "concurrency"]
published: false
---

## はじめに

> **この記事の3行まとめ**
> 1. 単一GPU・限られたVRAM環境では、重い処理をキューに並べるより**単一スロットの排他ロックで即座に `409 Conflict` を返す（Fail-Fast）**設計が、OOMや共有メモリ退避による失速を防ぎやすい。
> 2. Python標準ライブラリ＋FastAPIの最小サンプル（`guard.py` / `app.py`）と、外部CDN不要の単体監視HTML（`demo.html`）を切り出し、`pytest` と実サーバーで同時競合・例外時解放まで検証した。
> 3. 検証中に「初回 `import torch` に実測 **21.36秒** かかりロック解放がタイムアウトする」罠を踏み、`sys.modules.get("torch")` 参照へ直して解消した。

VRAM容量に余裕がないローカルGPU環境で推論APIや学習ジョブを動かしていると、UIの連打や別タブからの同時実行で2本目の重い処理が走り、そのまま **CUDA Out of Memory（OOM）** やホスト側共有メモリへの退避による極端な遅延が起きることがあります。

本記事では、ローカルAPIサーバー向けに組んでいた排他制御の設計思想を汎用化し、**最小のコードと単体で動く証跡用監視HTML** として切り出した構成と、実測で踏んだ落とし穴・検証ログをまとめます。

---

## 1. なぜキューイングではなく `409 Conflict` にしたのか

重いGPU処理を複数受け付けたとき、設計の選択肢は大きく「キューに積んで順番待ちさせる」か「**実行中なら即座に `409 Conflict` で弾く**」の2つに分かれます。

今回の用途（ローカル検証ツールや少人数向けWebUIのバックエンド）では、あえて **後者（Fail-Fast）** を採用しました。

- **待ち行列によるタイムアウト連鎖を防げる**：1件が数秒〜数十分かかるジョブをHTTPリクエストのまま待たせると、ブラウザやプロキシのタイムアウト後に裏で処理だけ走り続ける事故が起きやすい。
- **「今まさに別の処理がGPUを占有している」ことをUIへ即座に伝えられる**：`409 Conflict` のボディに実行中の `active_mode` や `active_run_id` を含めて返せば、フロントエンド側で重複ボタン押下を抑止したり、明確な案内を出したりできる。
- **例外や異常終了時の後始末を単純化できる**：単一スロットのロックと `finally` 解放だけに責務を絞ることで、状態不整合やゾンビロックのリスクを減らせる。

処理フローは次のとおりです。

```mermaid
flowchart TD
    A["HTTPリクエスト到着<br/>POST /api/jobs/inference または /training"] --> B{"threading.Lock 内で<br/>active_lease を確認"}
    B -- "使用中 (locked)" --> C["conflict カウンター加算<br/>イベント履歴へ 409 記録"]
    C --> D["即座に HTTP 409 Conflict 返却<br/>active_mode / active_run_id を通知"]
    B -- "空き (idle)" --> E["run_id 発行 & スロット確保"]
    E --> F["処理実行 (try)"]
    F -- "正常終了" --> G["cleanup_hook 実行 & ok 加算<br/>HTTP 200 OK 返却"]
    F -- "例外発生 (except BaseException)" --> H["cleanup_hook 実行 & error_released 加算<br/>HTTP 500 返却"]
    G --> I["finally: active_lease = None で必ず解放"]
    H --> I
```

---

## 2. 最小サンプルの構成と設計ポイント

切り出した最小サンプル一式は、リポジトリの [samples/gpu-exclusive-guard](https://github.com/ica28004/zenn-articles/tree/main/samples/gpu-exclusive-guard) に配置しています。

| ファイル | 役割 | リンク |
| :--- | :--- | :--- |
| `guard.py` | スレッドセーフな単一スロット排他ロックと状態管理 | [guard.py](https://github.com/ica28004/zenn-articles/blob/main/samples/gpu-exclusive-guard/guard.py) |
| `app.py` | FastAPI 最小サーバー（`409 Conflict` 応答・状態API・HTML配信） | [app.py](https://github.com/ica28004/zenn-articles/blob/main/samples/gpu-exclusive-guard/app.py) |
| `demo.html` | 外部CDN・ビルド不要の単体監視UI（波形・競合再現・ログ保存） | [demo.html](https://github.com/ica28004/zenn-articles/blob/main/samples/gpu-exclusive-guard/demo.html) |
| `test_guard.py` | 同時実行・二重解放防止・例外時解放・API競合の `pytest` | [test_guard.py](https://github.com/ica28004/zenn-articles/blob/main/samples/gpu-exclusive-guard/test_guard.py) |
| `README.md` | 単体起動・API一覧・`demo.html` の開き方 | [README.md](https://github.com/ica28004/zenn-articles/blob/main/samples/gpu-exclusive-guard/README.md) |
| `build_log.md` | 各作業の開始・終了時刻と実測所要時間ログ | [build_log.md](https://github.com/ica28004/zenn-articles/blob/main/samples/gpu-exclusive-guard/build_log.md) |

### `guard.py` の4つの設計ポイント

排他ガード本体は外部依存なしの Python 標準ライブラリだけで書いており、次の4点を意識しました。

1. **`threading.Lock` による原子的チェックと状態遷移**
   `acquire()` の中で「空き確認」と「`Lease` の登録」を1つのロック区間に閉じ込めているため、複数スレッドが同時に到達しても通るのは必ず1件だけになります。
2. **`@contextmanager def hold(...)` と `except BaseException` による確実な解放**
   呼び出し側が `with guard.hold("inference"):` で囲むだけで、通常終了時は `ok`、例外発生時は `error_released` として記録しつつ確実にスロットを解放します。
3. **`run_id` 照合による二重解放・他ジョブ誤解放の防止**
   `release(lease)` は `self._active_lease.run_id == lease.run_id` のときだけ解放を実行します。古いリースの遅延解放や二重解放で「後から走り始めた別ジョブのロック」を誤って解除しないための防御です。
4. **クリーンアップ処理が失敗しても解放を止めない**
   `release()` 内の `self._cleanup_hook()` を `try ... finally` で囲み、フック側が例外を投げても `self._active_lease = None` は必ず実行してデッドロックを防ぎます。

```python
@contextmanager
def hold(self, mode: str, *, request_id: str | None = None) -> Iterator[Lease]:
    """Context manager guaranteeing slot release even on exceptions."""
    lease = self.acquire(mode, request_id=request_id)
    try:
        yield lease
    except BaseException as exc:
        self.release(lease, failed=True, error_detail=f"{type(exc).__name__}: {exc}")
        raise
    else:
        self.release(lease, failed=False)
```

### `app.py` 実装時の注意点（`async def` と `def`）

FastAPI でダミー負荷（`time.sleep(...)`）を再現する際、エンドポイントを `async def` にしてしまうとイベントループが丸ごとブロックされ、同時リクエストが直列化されて `409 Conflict` が再現しなくなります。今回は同期関数 `def` で定義し、FastAPI（AnyIO）のスレッドプール上で並列実行させて競合を発生させています。

---

## 3. 実測で踏んだ罠：初回 `import torch`（21.36秒）によるタイムアウト

サンプルを実装して最初のライブサーバー検証を走らせたとき、思わぬところで **`httpx.ReadTimeout`**（5秒タイムアウト）を踏みました。

原因は、`guard.py` の既定クリーンアップ関数 `default_cleanup_vram()` の中に書いていた **遅延 `import torch`** でした。

```python
# 修正前：torch が環境にインストールされているだけで初回解放時に遅延インポートが走る
def default_cleanup_vram() -> None:
    gc.collect()
    try:
        import torch  # ここで CUDA 関連 DLL 読み込みが発生
        if torch.cuda.is_available():
            torch.cuda.empty_cache()
    except ImportError:
        pass
```

ダミー負荷だけの最小サーバーでは `torch` を一度も使っていないにもかかわらず、Python 環境に PyTorch が導入されていると、最初のジョブ解放（`with self._lock:` の中）で `import torch` が実行されます。この初回インポート時間を単体で実測したところ、手元環境では **21.36秒** かかっていました。

よく考えれば、**プロセス内でまだ `torch` を読み込んでいないなら、そもそも PyTorch の CUDA キャッシュも確保されていない** はずです。そこで `sys.modules.get("torch")` を参照し、すでに読み込み済みのときだけ `torch.cuda.empty_cache()` を呼ぶ実装へ切り替えました。

```python
# 修正後：すでにプロセスへ読み込まれている場合のみ CUDA キャッシュを解放
def default_cleanup_vram() -> None:
    """Trigger Python GC and release CUDA cache if PyTorch is already loaded."""
    gc.collect()
    torch = sys.modules.get("torch")
    if torch is not None and torch.cuda.is_available():
        torch.cuda.empty_cache()
```

この修正により、PyTorch 未使用時のロック解放はミリ秒未満に収まり、以降のライブ検証・`pytest` ともにタイムアウトなしで安定しました。

---

## 4. 証跡向け動作確認 HTML（`demo.html`）

排他制御の挙動をAPIログだけでなく目視でも確認できるよう、外部CDN・ビルドツール不要の単体HTML（`demo.html`）を同梱しています。

- **上部ステータス**：現在の実行モード（`IDLE` / `INFERENCE` / `TRAINING`）、ロック状態バッジ、`active_run_id`、`200 OK` / `409 Conflict` / `例外解放` の累計カウンターを表示。
- **中央モニター（HTML5 Canvas）**：状態連動のリアルタイム波形を描画（待機は低振幅、推論・学習は高振幅、`409 Conflict` 発生時はスパイクと赤系マーカーを描画）。※実GPU計測値ではなく、排他ロック状態とHTTP応答に連動した可視化であることを画面内にも明記しています。
- **操作ボタン**：`推論開始`、`学習開始`、`連打テスト（競合再現）`、`例外解放テスト (fail=true)`、`カウンター初期化`、さらに証跡用の **JSON / TXT ダウンロード** を備えています。
- **下部スクロールログ**：ミリ秒タイムスタンプ、HTTPステータス、モード、ロック保持時間、リクエストIDを新しい順に先頭へ流し込みます。
- **単体フォールバック**：`uvicorn` なしで `demo.html` を直接開いた場合（`file://`）は、自動で `STANDALONE SIM` モードに切り替わり、ブラウザ内の疑似ロックで一通りの挙動を確認できます。

![動作確認画面](/images/vram-exclusive-guard-demo.png)

---

## 5. 実測検証ログ（`pytest` と実サーバー競合テスト）

最終編集後に実行したテスト・実サーバー検証の実測結果です。

### ① `pytest`（11件すべて PASS / 0.74秒）

```text
zenn-articles/samples/gpu-exclusive-guard/test_guard.py::test_acquire_and_release_updates_state_and_counters PASSED [  9%]
zenn-articles/samples/gpu-exclusive-guard/test_guard.py::test_concurrent_conflict_returns_busy_error PASSED [ 18%]
zenn-articles/samples/gpu-exclusive-guard/test_guard.py::test_parallel_burst_allows_exactly_one_winner PASSED [ 27%]
zenn-articles/samples/gpu-exclusive-guard/test_guard.py::test_exception_releases_lock_and_increments_error_counter PASSED [ 36%]
zenn-articles/samples/gpu-exclusive-guard/test_guard.py::test_cleanup_hook_exception_still_releases_lock PASSED [ 45%]
zenn-articles/samples/gpu-exclusive-guard/test_guard.py::test_stale_or_double_release_cannot_unlock_other_job PASSED [ 54%]
zenn-articles/samples/gpu-exclusive-guard/test_guard.py::test_invalid_mode_raises_value_error PASSED [ 63%]
zenn-articles/samples/gpu-exclusive-guard/test_guard.py::test_api_demo_and_status_endpoints PASSED [ 72%]
zenn-articles/samples/gpu-exclusive-guard/test_guard.py::test_api_concurrent_requests_return_409 PASSED [ 81%]
zenn-articles/samples/gpu-exclusive-guard/test_guard.py::test_api_failure_releases_lock_for_next_request PASSED [ 90%]
zenn-articles/samples/gpu-exclusive-guard/test_guard.py::test_api_reset_blocked_while_locked_and_works_when_idle PASSED [100%]
======================== 11 passed, 1 warning in 0.74s ========================
```

### ② 実サーバー（`uvicorn` + `httpx`）での競合・例外解放テスト

1件目の `inference`（`duration_ms=800`）を実行中に、120ms 遅れて `inference` / `training` 混在の5リクエストを並列送信し、続けて `fail=true` での例外解放と復帰を確認した結果です。

```text
[CHECK] GET / -> HTTP 200, bytes=36099
[BURST #0] /api/jobs/inference -> HTTP 200 elapsed=812.0ms req=live-holder-0 hold_ms=796.0 detail=ok
[BURST #1] /api/jobs/inference -> HTTP 409 elapsed=0.0ms req=live-contend-1 hold_ms=0 detail=Resource busy: active_mode=inference (run_id=inf-8129c94f) blocks requested_mode=inference.
[BURST #2] /api/jobs/training -> HTTP 409 elapsed=15.0ms req=live-contend-2 hold_ms=0 detail=Resource busy: active_mode=inference (run_id=inf-8129c94f) blocks requested_mode=training.
[BURST #3] /api/jobs/inference -> HTTP 409 elapsed=15.0ms req=live-contend-3 hold_ms=0 detail=Resource busy: active_mode=inference (run_id=inf-8129c94f) blocks requested_mode=inference.
[BURST #4] /api/jobs/training -> HTTP 409 elapsed=15.0ms req=live-contend-4 hold_ms=0 detail=Resource busy: active_mode=inference (run_id=inf-8129c94f) blocks requested_mode=training.
[BURST #5] /api/jobs/inference -> HTTP 409 elapsed=15.0ms req=live-contend-5 hold_ms=0 detail=Resource busy: active_mode=inference (run_id=inf-8129c94f) blocks requested_mode=inference.
[FAIL_RELEASE] /api/jobs/training (fail=true) -> HTTP 500 locked=False detail=Simulated job failure for lock-release test
[RECOVER] /api/jobs/inference -> HTTP 200 run_id=inf-585f12ac hold_ms=171.0ms
```

最終 `/api/status` のカウンターは `{"ok": 2, "conflict": 5, "error_released": 1, "cleanup_calls": 3}`、`locked: false` でした。`409 Conflict` はいずれも `0.0〜15.0ms` で即時拒否できています。

### ③ 画面レイアウトと未確認事項

- **画面表示（Headless Edge）**：デスクトップ幅 `1280x900` およびモバイル幅 `375x812`（`innerWidth=375`, `scrollWidth=360`）で横はみ出しゼロを確認しました。
- **未確認事項**：このサンプルは Python のダミー負荷（`time.sleep`）で検証しているため、実際のGPUモデルを実行した際のVRAM解放速度や断片化解消の挙動は各フレームワーク・モデルサイズに依存します。

---

## 6. 制作時間ログ（`build_log.md` サマリー）と制作環境

各工程の開始・終了時刻をコマンドで実測した所要時間ログです（詳細は [build_log.md](https://github.com/ica28004/zenn-articles/blob/main/samples/gpu-exclusive-guard/build_log.md)）。

### STEP 1：サンプル実装・証跡 HTML・検証

| 作業項目 | 開始時刻 | 終了時刻 | 所要時間 |
| :--- | :--- | :--- | :--- |
| 1. 調査・設計（リポジトリ確認・設計参照・環境確認） | `2026-12-14T23:06:55+09:00` | `2026-12-14T23:09:55+09:00` | 180秒（3分00秒） |
| （計画策定・オーケストレーション切替） | `2026-12-14T23:09:55+09:00` | `2026-12-14T23:11:58+09:00` | 123秒（2分03秒） |
| 2. ブランチ作成・Python 実装（`guard.py` / `app.py` / `test_guard.py`） | `2026-12-14T23:11:58+09:00` | `2026-12-14T23:12:30+09:00` | 32秒 |
| 3. 証跡 HTML 作成（`demo.html`） | `2026-12-14T23:12:30+09:00` | `2026-12-14T23:13:19+09:00` | 49秒 |
| 4. テスト・実サーバー検証・画面確認（`pytest` / `uvicorn` / Edge） | `2026-12-14T23:13:19+09:00` | `2026-12-14T23:22:29+09:00` | 550秒（9分10秒） |
| 5. ドキュメント整備・匿名化チェック（`README.md` / `build_log.md`） | `2026-12-14T23:22:29+09:00` | `2026-12-14T23:22:51+09:00` | 22秒 |
| **STEP 1 コミット前小計（1〜5 合計）** | **`2026-12-14T23:06:55+09:00`** | **`2026-12-14T23:22:51+09:00`** | **956秒（15分56秒）** |
| 6. Git コミット・push・PR 作成 | `2026-12-14T23:23:33+09:00` | `2026-12-15T00:36:39+09:00` | 未計測（計画レビュー待機区間を含むため） |

### STEP 2：記事下書き作成（`published: false`）

| 作業項目 | 開始時刻 | 終了時刻 | 所要時間 |
| :--- | :--- | :--- | :--- |
| 2-1. PR #1 マージ・`main` 同期 | `2026-12-15T00:39:20+09:00` | `2026-12-15T00:39:27+09:00` | 7秒 |
| 2-2. Zenn 記事下書き執筆（`articles/vram_exclusive_guard.md`） | `2026-12-15T00:39:27+09:00` | `2026-12-15T00:40:08+09:00` | 41秒 |
| 2-3. `build_log` 追記・匿名化チェック・品質検証 | `2026-12-15T00:40:08+09:00` | `2026-12-15T00:40:17+09:00` | 9秒 |
| **STEP 2 合計（2-1〜2-3）** | **`2026-12-15T00:39:20+09:00`** | **`2026-12-15T00:40:17+09:00`** | **57秒** |

### 制作環境・進め方

- 使用モデル：`Orchestrator Gemini 4 Neon (High)`（切り出し実装・`pytest` 検証は AI と協働、排他仕様の境界条件・匿名化チェック・最終レビューは人間が担当）
- 実測所要時間：STEP 1 コミット前小計 `956秒（15分56秒）`（PR作成区間は待機時間を含むため未計測）、STEP 2 実測 `57秒`（詳細は `samples/gpu-exclusive-guard/build_log.md` を参照）
