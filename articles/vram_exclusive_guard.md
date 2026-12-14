---
title: "単一GPUのVRAM競合を409 Conflictで防ぐ最小排他ガード実装と検証ログ"
emoji: "🛡️"
type: "tech"
topics: ["python", "fastapi", "gpu", "pytest", "concurrency"]
published: false
---

## はじめに

> **この記事の3行まとめ**
> 1. 単一GPU・限られたVRAM環境では、重い処理をキューで待つより**単一スロットの排他ロックで即座に `409 Conflict` を返す（Fail-Fast）**方が、OOMや共有メモリ退避による失速を防ぎやすい。
> 2. 排他ロジック（`guard.py` / `app.py`）と単独監視HTML（`demo.html`）を作成し、`pytest` 11件の単体テストに加えて実機GPU（VRAM 6GB）で確保中・解放後の実測値を取った。
> 3. 検証の過程で、遅延 `import torch` が初回 **21.36秒** かかりロック解放を詰まらせる罠を実測で見つけ、`sys.modules.get("torch")` 参照へ切り替えて解消した。

単一GPU（VRAM 6GB）の1マシンで、音声生成（推論）と声のモデル作成（学習）を同時に回していたところ動作が不安定になり、ボトルネック解消の方法を検討しました。

そこで、処理を RAM へ逃がしたり VRAM の限界まで詰めたりするのではなく、順番待ちもさせずに先着1枠だけ専用で通し、使用中のリクエストは `409 Conflict` で即座に逃がして終了時（例外時を含む）に必ず枠を返す逃げ方を最小サンプルとして実装・実測しました。潤沢ではない単一GPU環境で処理のやり直しを減らすため、動いている処理は落とさず最後まで安全に終わらせ、後続は `409 Conflict` で即座に逃がし、例外時もロックだけは残さない仕組みとして作りました。本記事では、その設計から単体テスト・実機計測・AI での検証の進め方までを順に整理します。

---

## 第1部：仕組みとその実装、テストの考え方

### 1. 排他ロジック作成

#### なぜキューイングではなく `409 Conflict` にしたのか

ローカル検証ツールや少人数向けWebUIのバックエンドでは、リクエストをキューに積んで待たせるよりも、**「今まさに別の重い処理がGPUを使っている」ことを `409 Conflict` で即座に返す（Fail-Fast）** 設計にしました。

- **待ち行列によるタイムアウト連鎖を防げる**：数秒〜数十分かかる処理をHTTPのまま待たせると、クライアント側のタイムアウト後に裏でジョブだけ走り続ける事故が起きやすい。
- **UIへ実行中ジョブをそのまま伝えられる**：`409` のJSONボディに `active_mode` と `active_run_id` を含めることで、画面側に「何が占有しているか」を表示できる。
- **異常系の解放が単純になる**：単一スロットのロックと `finally` 解放だけに責務を絞れるため、ゾンビロックを追いやすい。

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

#### `guard.py` と `app.py` の設計ポイント

排他ガード本体（[guard.py](https://github.com/ica28004/zenn-articles/blob/main/samples/gpu-exclusive-guard/guard.py)）は Python 標準ライブラリだけで構成し、FastAPI サンプル（[app.py](https://github.com/ica28004/zenn-articles/blob/main/samples/gpu-exclusive-guard/app.py)）と分離しています。

1. **`threading.Lock` による原子的チェックと確保**：`acquire()` 内で空き確認と `Lease` 登録を同一ロック区間に閉じ込め、複数スレッドの同時突入でも通過するのは1件だけに限定。
2. **`hold()` コンテキストマネージャと `except BaseException`**：通常終了は `ok`、例外時は `error_released` を記録して確実にロックを解放。
3. **`run_id` 照合による誤解放防止**：`release(lease)` は保持中の `active_lease.run_id` と一致するときのみ解除するため、二重解放や古いリースの遅延解放で別ジョブのロックを壊さない。
4. **`cleanup_hook` 例外時の防御**：`release()` 内の `finally:` で `self._active_lease = None` を実行し、クリーンアップ処理が失敗してもデッドロックさせない。
5. **FastAPI 側は同期 `def` エンドポイントにする**：ダミー負荷に `time.sleep()` を使う際、`async def` にするとイベントループ自体が停止してリクエストが直列化し、`409 Conflict` が再現しなくなるため、同期 `def` にしてスレッドプール上で並列到達させる。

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

#### 初回 `import torch`（21.36秒）の回避

最初の実装では、`default_cleanup_vram()` の中で毎回 `import torch` を遅延インポートしていました。ところが、PyTorch が入っている環境でダミー負荷のライブサーバー検証を走らせたところ、初回リクエスト解放時に `httpx.ReadTimeout`（5秒）が発生しました。

原因を切り分けて `import torch` 単体の所要時間を測ると、手元環境のコールドスタートでは **21.36秒** かかっていました（OSキャッシュが効いた後の再インポートでも **5.337秒**）。ロック内でこの遅延が起きると、解放完了まで後続の処理もクライアントも待たされます。

よく考えれば、**プロセス内にまだ `torch` が読み込まれていないなら、PyTorch の CUDA キャッシュも確保されていない** はずです。そこで `sys.modules.get("torch")` を参照し、すでに読み込み済みのときだけ `torch.cuda.empty_cache()` を呼ぶように修正しました。

```python
# 修正前：ダミーサーバーなど torch 未使用時でも初回解放で遅延インポートが走る
def default_cleanup_vram() -> None:
    gc.collect()
    try:
        import torch  # 手元実測で初回 21.36秒
        if torch.cuda.is_available():
            torch.cuda.empty_cache()
    except ImportError:
        pass
```

```python
# 修正後：すでに読み込まれている場合のみ CUDA キャッシュを解放
def default_cleanup_vram() -> None:
    """Trigger Python GC and release CUDA cache if PyTorch is already loaded."""
    gc.collect()
    torch = sys.modules.get("torch")
    if torch is not None and torch.cuda.is_available():
        torch.cuda.empty_cache()
```

---

### 2. 実測用の単独画面作成

APIの応答や競合スパイクを目視で確認し、そのまま証跡として残せるよう、外部CDN・ビルド不要の単体HTML（[demo.html](https://github.com/ica28004/zenn-articles/blob/main/samples/gpu-exclusive-guard/demo.html)）を作成しました。

#### `API CONNECTED` と `STANDALONE SIM` の 2 モード

`demo.html` は開き方に応じて通信モードを自動で切り替えます。

| モード表示 | 発動条件 | 動作内容 |
| :--- | :--- | :--- |
| **`API CONNECTED`** | `uvicorn app:app` 起動中の `http://127.0.0.1:8000/` から閲覧 | 250ms 間隔で `/api/status` をポーリングし、各操作で実際の FastAPI エンドポイントへ `POST` |
| **`STANDALONE SIM`** | `demo.html` を `file://` で直接開いた場合や API 未接続時 | ブラウザ内のインメモリ疑似ロックへ自動フォールバックし、サーバー無しでも一通りの画面挙動を体験可能 |

#### 操作ボタンと状態連動波形の役割

- **上部ステータス＆累計カウンター**：現在の実行モード（`IDLE` / `INFERENCE` / `TRAINING`）、ロック状態バッジ（`UNLOCKED` / `LOCKED` / `LOCKED / 409` / `500 RELEASED`）、`active_run_id`、`HOLD ELAPSED`、`200 OK` / `409 Conflict` / `例外解放` の累計数を表示します。
- **各ボタンの役割**：
  - `推論開始` / `学習開始`：それぞれ `POST /api/jobs/inference`（1200ms）・`POST /api/jobs/training`（2200ms）を送信し、ロック保持中の挙動を確認する。
  - `連打テスト（競合再現）`：1件目の `training` を確保した 60ms 後に 5 件を並列送信し、`200 OK` と `409 Conflict` の同時発生を再現する。
  - `例外解放テスト (fail=true)`：擬似例外を発生させて `HTTP 500` を返し、ロックが確実に解放されることを確かめる。
  - `証跡ログ保存`（`JSON` / `TXT`）：表示中のカウンターとタイムスタンプ付きイベント履歴をそのままダウンロードする。
  - `カウンター初期化`：`POST /api/reset`（ロック中は `409` で拒否）。
- **HTML5 Canvas 状態連動波形**：待機中は緑の低振幅、推論・学習中はオレンジ系の高振幅、`409 Conflict` 発生時は赤スパイク＋`409` マーカー、例外解放時は破線マーカーを流します。※なお、この波形は **実GPUのハードウェア計測値ではなく、排他ロック状態とHTTP応答に連動した可視化** である旨を画面内にも明記しています。

---

### 3. 単体テストで機能確認

排他ロジックとFastAPIルーターの基本契約が壊れないことを確かめるため、[test_guard.py](https://github.com/ica28004/zenn-articles/blob/main/samples/gpu-exclusive-guard/test_guard.py) に **11件の `pytest`** を実装しました。

#### `pytest` 11 件で守る範囲

- **排他ユニット（7件）**：取得・解放の状態遷移とカウンター更新、保持中の別スレッド競合（`ResourceBusyError`）、`threading.Barrier(10)` による10並列突入で勝者が厳密に1件だけになること、例外送出時の自動解放、`cleanup_hook` 例外時のロック解放維持、二重解放・旧リースによる誤解放防止、不正モード時の `ValueError`。
- **FastAPI 統合（4件）**：`GET /`, `/demo`, `/api/status` の正常応答、`TestClient` + 6スレッド並列突入での `200`×1 / `409`×5、擬似例外（`fail=true`）後のロック解放と次リクエスト復帰、ロック中の `/api/reset` 拒否と待機中の初期化。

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
======================== 11 passed, 1 warning in 0.78s ========================
```

#### `pytest` が画面波形に連動しない理由と切り分け

ここで大事な境界があります。**`pytest` をどれだけ回しても、起動中の `uvicorn` やブラウザ上の `demo.html` の波形・カウンターは一切動きません。**

- **連動しない理由**：`test_guard.py` の FastAPI テストは `TestClient(create_app(GpuExclusiveGuard(...)))` をテスト関数ごとにインメモリ生成して終了するため、別プロセスで動いている `uvicorn` サーバーとはメモリ空間も `GpuExclusiveGuard` インスタンスも共有しません。
- **実GPUとの切り分け**：`pytest` では `cleanup_hook=lambda: None` と `time.sleep` を使い、純粋なスレッド排他・例外解放・HTTPステータス契約だけを切り離して高速に検証しています。実際の CUDA メモリ増減は次の第4章で実機計測しました。
- **複数ワーカーとの切り分け**：今回の `threading.Lock` は **単一プロセス（`uvicorn --workers 1`）** が前提です。複数ワーカーや複数コンテナへ広げる場合は、プロセス間ロック（ファイルロック、Redis 等）へ差し替える必要があります。

---

### 4. このマシンでの実測値計測と波形スクショ

`pytest` では測れない **実機GPU上の VRAM 増減と解放時間**、および **実際の `uvicorn` サーバー＋ブラウザ表示（`API CONNECTED`）** を手元マシンで計測しました。

#### ① 実機 GPU（VRAM 6GB）での計測結果

測定環境：`NVIDIA GeForce GTX 1660 Ti`（総 VRAM `6144 MiB`）/ `PyTorch 2.1.2+cu121`。
`nvidia-smi` による GPU 全体の VRAM 使用量と、`torch.cuda.memory_allocated()` / `memory_reserved()`、および `GpuExclusiveGuard` の解放処理時間を実測した結果は以下のとおりです。

| 計測フェーズ | `nvidia-smi` 使用 / 空き (MiB) | `torch` allocated / reserved (MiB) | ロック / 競合 / 解放所要時間 |
| :--- | :--- | :--- | :--- |
| **Phase A：`torch` 未読込（アイドル）** | `1278` / `4689` | 未読込（`sys.modules` 不在） | 保持〜解放：`2.017 ms`（遅延読込なし） |
| **Phase B：`import torch`＋CUDA 初期化後** | `1343` / `4624` | `0.0` / `0.0` | `import torch`：`5.337 s`（初回コールド実測は `21.36 s`） |
| **Phase C：`hold("inference")` 中（1024 MiB 確保）** | `2367` / `3600` | `1024.0` / `1024.0` | 競合 `acquire("training")` → `409` 相当を `0.05 ms` で拒否 |
| **Phase C：正常解放後（`del`＋`empty_cache`）** | `1343` / `4624` | `0.0` / `0.0` | 解放所要時間：`45.083 ms`（`locked=False`） |
| **Phase D：`hold("training")` 中（1024 MiB 確保）** | `2367` / `3600` | `1024.0` / `1024.0` | 例外送出直前にテンソル参照を解放（`del`） |
| **Phase D：例外送出後の自動解放** | `1343` / `4624` | `0.0` / `0.0` | 例外解放時間：`45.131 ms`（`locked=False`, `error_released=1`） |

#### ② 実サーバー（`uvicorn` + `httpx`）での競合・例外解放ログ

別プロセスで起動した `uvicorn app:app` に対し、`inference`（`800ms`）実行中に5件の競合リクエストを並列送信し、続いて `fail=true` の例外解放と正常復帰を実測したログです。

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

#### ③ `API CONNECTED` 状態の波形スクリーンショット

`uvicorn` へ接続した `demo.html` に対し、`500`（例外解放）→ `200 OK`（推論）→ `TRAINING` ロック保持中に `409 Conflict` を2件発生させた状態で撮影した画面です（`1280x1060` PNG / `146,301 bytes`）。

![動作確認画面](/images/vram-exclusive-guard-demo.png)

右上の `API CONNECTED`、`EXECUTION MODE: TRAINING`、`LOCK STATUS: LOCKED / 409`、累計カウンター（`200 OK: 1` / `409 Conflict: 2` / `例外解放: 1`）、波形モニター上の赤スパイク（`409`）、下部ログの `409`・`200`・`500` の全行が収まっていることを確認しました（モバイル幅 `375x812` のレイアウトも `scrollWidth=360 <= innerWidth=375` で横はみ出しゼロを確認済みです）。

---

### 5. 結果を取ってみてのまとめ

#### 分かったこと

- **409 即時拒否の応答性**：実機 VRAM を `1024 MiB` 確保した状態のユニット競合は `0.05 ms`、ライブの FastAPI サーバー越しでも `0.0〜15.0 ms` で `409 Conflict` を返せました。
- **CUDA コンテキストの固定費と解放時間**：`import torch`＋CUDA 初期化だけで `nvidia-smi` 上の消費が `1278 → 1343 MiB`（`+65 MiB`）増え、1024 MiB 確保後の `del`＋`empty_cache()`＋同期には約 `45 ms`（正常解放 `45.083 ms`、例外解放 `45.131 ms`）かかりました。一方、`torch` 未ロード時は `sys.modules.get("torch")` 参照のおかげで `2.017 ms` で解放が完了し、初回 `import torch`（21.36秒）の踏み抜きも起きません。
- **例外時にテンソル参照を切る必要性**：`except BaseException` で `guard.hold()` がロックを解放し `empty_cache()` を呼んでも、呼び出し側のローカル変数に CUDA テンソル参照が生き残っていると `nvidia-smi` の使用量は下がりません。ジョブ関数を抜ける（スタックフレームが破棄される）か明示的に `del` したうえで `release()` へ入る構造が重要だと再確認できました。

#### 残る課題

- **単一ワーカー前提**：プロセス内 `threading.Lock` のため、複数ワーカー（`--workers 2` 以上）や別プロセスで動く推論/学習にはそのままでは効きません。
- **実行中ジョブの強制中断・タイムアウト未実装**：長時間固まったジョブを自動タイムアウトで打ち切る仕組みやキャンセルAPIはこの最小サンプルには含めていません。
- **実モデル推論・ブラウザ手動連続操作の長期耐久は未計測**：今回の実機計測は `torch.empty` による 1024 MiB 単発確保とダミー負荷 API での検証であり、実モデルの断片化やブラウザ手動操作の長時間連続テストは未計測です。

こうした課題は残るものの、潤沢ではない単一GPU環境で処理のやり直しを減らすという目的に対しては、動いている処理を落とさず最後まで安全に終わらせ、後続は `409 Conflict` で即座に逃がし、例外時もロックだけは残さない仕組みとして機能することを実測で確認できました。

---

## 第2部：①をAIでどう対応するのか

### 6. 環境・制作ログの補足

サンプル一式は [samples/gpu-exclusive-guard](https://github.com/ica28004/zenn-articles/tree/main/samples/gpu-exclusive-guard) に置いてあります。

| ファイル | 役割 | リンク |
| :--- | :--- | :--- |
| `guard.py` | スレッドセーフな単一スロット排他ロックと状態管理 | [guard.py](https://github.com/ica28004/zenn-articles/blob/main/samples/gpu-exclusive-guard/guard.py) |
| `app.py` | FastAPI 最小サーバー（`409 Conflict` 応答・状態API・HTML配信） | [app.py](https://github.com/ica28004/zenn-articles/blob/main/samples/gpu-exclusive-guard/app.py) |
| `demo.html` | 外部CDN・ビルド不要の単体監視UI（2モード切替・波形・ログ保存） | [demo.html](https://github.com/ica28004/zenn-articles/blob/main/samples/gpu-exclusive-guard/demo.html) |
| `test_guard.py` | 同時実行・二重解放防止・例外時解放・API競合の `pytest` | [test_guard.py](https://github.com/ica28004/zenn-articles/blob/main/samples/gpu-exclusive-guard/test_guard.py) |
| `README.md` | 単体起動・API一覧・`demo.html` の開き方 | [README.md](https://github.com/ica28004/zenn-articles/blob/main/samples/gpu-exclusive-guard/README.md) |
| `build_log.md` | 各作業の開始・終了時刻と実測所要時間ログ | [build_log.md](https://github.com/ica28004/zenn-articles/blob/main/samples/gpu-exclusive-guard/build_log.md) |

#### `uv` を使った起動・テスト手順

リポジトリをクローンしたディレクトリで、`uv run` を使えばプロジェクト用の仮想環境を汚さずに単体テストと監視サーバーを試せます。

```bash
cd samples/gpu-exclusive-guard

# 1. 単体テスト（pytest 11件）の実行
uv run --with fastapi --with httpx --with pytest pytest -v test_guard.py

# 2. FastAPI 監視サーバーの起動（起動後に http://127.0.0.1:8000/ を開く）
uv run --with fastapi --with uvicorn uvicorn app:app --host 127.0.0.1 --port 8000
```

#### 累計実測時間ログ（`build_log.md` サマリー）

各工程のコマンド実行時刻（ISO 8601 / JST）の実測値です。計画レビューや人間確認の待機を含む区間は推測せず「未計測」としています。

| フェーズ / 作業項目 | 開始時刻 | 終了時刻 | 実測所要時間 |
| :--- | :--- | :--- | :--- |
| **STEP 1**：調査・設計〜実装・HTML・検証・ドキュメント（1〜5 小計） | `2026-12-14T23:06:55+09:00` | `2026-12-14T23:22:51+09:00` | **956秒（15分56秒）** |
| STEP 1（6. Git コミット・push・PR 作成） | `2026-12-14T23:23:33+09:00` | `2026-12-15T00:36:39+09:00` | 未計測（計画レビュー待機区間を含むため） |
| **STEP 2**：PR #1 マージ・初稿執筆・匿名化検証（2-1〜2-3 合計） | `2026-12-15T00:39:20+09:00` | `2026-12-15T00:40:17+09:00` | **57秒** |
| **STEP 3**：初回画像撮影・公開反映・push（3-1〜3-3 合計） | `2026-12-15T00:45:49+09:00` | `2026-12-15T00:48:15+09:00` | **115秒（1分55秒）** |
| STEP 4（4-1. 実機 GPU/VRAM 計測） | `2026-12-15T01:25:56+09:00` | `2026-12-15T01:27:49+09:00` | 113秒（1分53秒） |
| STEP 4（4-2. API 接続状態の波形スクショ再撮影・目視確認） | `2026-12-15T01:27:49+09:00` | `2026-12-15T01:28:38+09:00` | 49秒 |
| STEP 4（4-3. 記事 7 章構成リライト） | `2026-12-15T01:28:38+09:00` | `2026-12-15T01:29:30+09:00` | 52秒 |
| STEP 4（4-4. `pytest` 再実行・`build_log` 追記・匿名化チェック） | `2026-12-15T01:29:30+09:00` | `2026-12-15T01:29:42+09:00` | 12秒 |
| **STEP 4 小計（4-1〜4-4）** | **`2026-12-15T01:25:56+09:00`** | **`2026-12-15T01:29:42+09:00`** | **226秒（3分46秒）** |
| **累計実測作業時間（STEP 1 コミット前 + STEP 2 + STEP 3 + STEP 4）** | — | — | **1354秒（22分34秒）** |

---

### 7. Gemini の NEON オーケストレーションの力量

今回のサンプル切り出し・検証・記事化は、設計判断を行う計画フェーズと実装・検証を行う実行フェーズを分ける **`Orchestrator Gemini 4 Neon (High)`** を使って進めました。

#### AI 側で自走・協働できた範囲（事実ベース）

- 既存コードの排他思想（単一スロット・`409 Conflict`・例外解放）を読み取り、外部依存なしの `guard.py`・FastAPI サーバー `app.py`・単体HTML `demo.html` へ切り出す実装。
- `pytest` 11件の作成と実行、ライブ `uvicorn` サーバーへの並列負荷テスト、およびその途中で露見した **初回 `import torch`（21.36秒）遅延の特定と `sys.modules.get("torch")` 参照への修正**。
- 実機 GPU での `nvidia-smi` / `torch.cuda.memory_allocated()` 計測スクリプト作成・実行、Headless Edge での PC（1280px）/ モバイル（375px）画面検証と横はみ出し修正、NG語・文字コード検査。
- 役割分担：切り出し実装・`pytest` 検証は AI と協働、排他仕様の境界条件・匿名化チェック・最終レビューは人間が担当しました。

#### 方向性がズレたため人間が調整した点

一方で、オーケストレーション任せのままにすると記事や検証の焦点がぼやける場面もあり、次の3点は人間側から軌道修正しています。

1. **疑似待機（`time.sleep`）の検証だけでなく、実機 VRAM 計測を追加した点**：当初はダミー負荷と `200` / `409` のHTTPステータス検証だけで完結する流れになっていたため、実際に `nvidia-smi` と `torch.cuda.memory_allocated()` で「本当に確保・解放されているか」「解放に何ミリ秒かかるか」をこのマシンで測らせました。
2. **読者が追える開発順の構成へ組み替えた点**：初期の下書きは実測ログやオーケストレーションの話題が前後していたため、「排他ロジック作成 → 単独画面作成 → 単体テスト → 実機計測とスクショ → まとめ → 環境・制作ログ補足 → Gemini NEON オーケストレーション評価」という読者が手を動かしながら追える 7 章構成へ並べ替えました。
3. **公開前に `published: false` へ戻して、手元で `uv` 環境と挙動を確かめた点**：画像未配置の指摘後に一旦公開状態へ進みかけたのを `published: false` へ戻し、人間側でも `uv` 環境での再現手順や画面・計測値の妥当性を確かめてから公開判断する形に切り替えました。

- 実測所要時間（`build_log.md` 累計）：実測作業累計 `1354秒（22分34秒）`（内訳：STEP 1 コミット前 `956秒` / STEP 2 `57秒` / STEP 3 `115秒` / STEP 4 `226秒`。PR作成・待機区間は未計測）
