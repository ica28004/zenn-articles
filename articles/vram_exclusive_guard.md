---
title: "単一GPUのVRAM競合を409 Conflictで防ぐ最小排他ガード実装と検証ログ"
emoji: "🛡️"
type: "tech"
topics: ["python", "fastapi", "gpu", "pytest", "concurrency"]
published: false
---

## はじめに

単一 GPU（VRAM 6GB）の 1 マシンで音声生成（推論）と声のモデル作成（学習）を同時実行したところ動作が不安定になりました。潤沢ではない環境で処理のやり直しを減らすため、**「動いている処理は落とさず、後続は `409 Conflict` で逃がし、例外時もロックは残さない」** 最小の門番（排他ガード）を作り、AI を使って単体テスト・実機計測・ログ再生 HTML まで検証した記録です。

- **検証の役割分担**：合否確認は **`pytest` 11 件**と実機計測（**`measure_real_vram.py`**）が担当し、**`demo.html`** は実測 JSONL ログから波形とイベントを再現する体験・再生専用にしました。
- **実測で見つけた罠と学び**：遅延 `import torch`（初回 **21.36 秒**）を `sys.modules.get("torch")` で回避した修正と、目的を言語化しきれず HTML がエミュレーター化した AI 活用の四苦八苦も振り返ります。

---

## 1. 背景と検証の流れ：VRAM 6GB に「門番」を置くまで

限られた VRAM（6GB）で重い推論と学習が重なると、OOM や共有メモリ退避による失速で実行中の処理ごとやり直しになりがちです。そこで本サンプルでは **「1 つのバックエンドプロセス内に推論・学習エンドポイントが同居する個人・少人数ツール」** を前提に、順番待ちキューではなく **先着 1 枠・使用中は即 `409 Conflict`（Fail-Fast）** を選びました。

- **タイムアウト連鎖を防ぐ**：数分〜数十分かかる学習を HTTP のまま待たせず、占有中の `active_mode` / `active_run_id` を UI へ即通知し「終了後に再実行」を促せる（短い推論を順番にさばきたい用途ならジョブキューが向きます）。
- **異常系の解放を単純に保つ**：単一スロットのロックと `finally` 解放に責務を絞れ、ゾンビロックを追いやすい。
- **前提の境界**：プロセス内 `threading.Lock` のため、別プロセス起動の推論・学習や複数ワーカー構成の競合は対象外です（別プロセス間ロックが必要）。

AI と協働しながら、次の 4 段階で検証を進めました。

1. 標準ライブラリのみの排他ガード（`guard.py`）と最小 FastAPI サーバー（`app.py`）を切り出し実装。
2. `pytest` 11 件（`test_guard.py`）で同時突入・例外解放・`409` 応答の契約を確認。
3. 実機 GPU（GTX 1660 Ti / VRAM 6GB）で `measure_real_vram.py` と実サーバー負荷を計測し、`real_vram_log.jsonl`（9 イベント）を取得。
4. 検証結果を疑似体験できる実測ログ再生専用ビューア（`demo.html`）を作成。

---

## 2. 排他ガードの設計・実装と検証

### 2-1. 排他フローと実装ポイント

```mermaid
flowchart TD
    A["POST /api/jobs/inference または /training"] --> B{"threading.Lock 内で<br/>active_lease 確認"}
    B -- "使用中" --> C["conflict 加算・履歴記録<br/>即 HTTP 409 Conflict 返却"]
    B -- "空き" --> D["run_id 発行 & 確保"]
    D --> E["処理実行 (try)"]
    E -- "正常" --> F["cleanup_hook & ok 加算 / 200"]
    E -- "例外 (BaseException)" --> G["cleanup_hook & error_released 加算 / 500"]
    F --> H["finally: active_lease = None で解放"]
    G --> H
```

- **原子的確保（`guard.py`）**：`acquire()` 内で空き確認と `Lease` 登録を `threading.Lock` 内に閉じ込め、同時突入の勝者を 1 件に限定（許可モード：`inference` / `training` / `swap`）。
- **例外解放と誤解放防止**：`hold()` の `except BaseException` と `release()` 内の `finally: self._active_lease = None` で `cleanup_hook` 失敗時もデッドロックを防ぎ、`run_id` 一致時のみ解除して二重・旧リース解放を防止。
- **VRAM 回収の注意点**：`guard.py` が保証するのは**ロック解放と `empty_cache()` 呼び出しまで**です。呼び出し側のスコープに CUDA テンソルや常駐モデルの参照が残ったままだと `empty_cache()` 時点で VRAM は下がらないため、ジョブ関数を分離するか `try/finally` で参照破棄（`del`）してから `hold()` を抜ける設計が必要です。
- **FastAPI 側（`app.py`）**：`time.sleep` ダミー負荷で並列到達させるため同期 `def` エンドポイントを採用し、`GET /` と `GET /demo` の両方で `demo.html` を配信（不在時は `404`）。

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

### 2-2. 初回 `import torch`（21.36 秒）の回避

当初は `default_cleanup_vram()` 内で遅延 `import torch` していましたが、ダミー負荷サーバーの初回解放で `httpx.ReadTimeout`（5 秒）が発生しました。単体計測すると `import torch` は初回コールドで **21.36 秒**、OS キャッシュ有効時の再計測でも **5.337 秒**（後述の実機計測スクリプト実行時は **5.1 秒**）かかりました。

本番で一度 `torch` を読み込んだ後は通常どおり `empty_cache()` が動きますが、`torch` 未使用のテストやモデル未ロード経路で不要な遅延インポートを踏み抜かないよう、`sys.modules.get("torch")` で読込済みのときだけ解放する形へ修正しました。

```python
def default_cleanup_vram() -> None:
    """Trigger Python GC and release CUDA cache if PyTorch is already loaded."""
    gc.collect()
    torch = sys.modules.get("torch")
    if torch is not None and torch.cuda.is_available():
        torch.cuda.empty_cache()
```

### 2-3. 単体テスト（`pytest` 11 件）

`test_guard.py` は排他ユニット **7 件**（状態遷移、競合 `ResourceBusyError`、`threading.Barrier(10)` 10 並列単一勝者、例外解放、`cleanup_hook` 例外時の解放維持、二重・旧リース誤解放防止、不正モード `ValueError`）と FastAPI 統合 **4 件**（`/`・`/demo`・`/api/status` 応答、6 スレッド並列の `200`×1 / `409`×5、`fail=true` 例外後の復帰、ロック中 `/api/reset` 拒否）で構成されます。

```text
test_guard.py（排他ユニット 7件 + FastAPI 統合 4件）
======================== 11 passed, 1 warning in 0.80s ========================
```

`pytest` は `cleanup_hook=lambda: None` と `time.sleep` で論理排他と HTTP 契約のみを検証する責務です。

### 2-4. 実機 GPU 計測（`measure_real_vram.py`）と実サーバー負荷

測定環境は `NVIDIA GeForce GTX 1660 Ti`（総 VRAM `6144 MiB`）/ `PyTorch 2.1.2+cu121` です。ここでは実モデルではなく **`torch.empty` による 1024 MiB テンソル確保・明示 `del`・`empty_cache()`** を使い、`measure_real_vram.py` で `nvidia-smi` と `torch.cuda.memory_allocated()` を計測して `real_vram_log.jsonl`（全 9 イベント・ピーク `2381 MiB`）へ記録しました。

| フェーズ（全 9 イベント） | `nvidia-smi` 使用/空き (MiB) | `torch_allocated_mib` | 所要時間 / 結果 |
| :--- | :--- | :--- | :--- |
| `idle_no_torch`（未読込アイドル） | `1293` / `4674` | `null` | `0.0 ms`（ベースライン） |
| `guard_release_no_torch`（未読込保持〜解放） | `1293` / `4674` | `null` | `2.051 ms`（遅延読込回避） |
| `cuda_init_baseline`（`import torch`＋初期化） | `1357` / `4610` | `0.0` | `5.1 s`（初回コールド実測 `21.36 s`） |
| `inference_alloc`（1024 MiB 確保） | `2381` / `3586` | `1024.0` | `2.515 ms` |
| `conflict_rejected`（同時要求 2 件：`409`） | `2381` / `3586` | `1024.0` | `training` `0.056 ms` / `inference` `0.067 ms` |
| `inference_released`（正常解放） | `1357` / `4610` | `0.0` | `45.553 ms`（`locked=False`） |
| `training_alloc`（1024 MiB 確保） | `2381` / `3586` | `1024.0` | `2.622 ms` |
| `training_error_released`（例外解放：`500`） | `1357` / `4610` | `0.0` | `49.764 ms`（`locked=False`, `error_released=1`） |

※ `conflict_rejected` は `training` / `inference` 要求の 2 イベントを 1 行にまとめており計 9 イベントです（`inference_alloc` 時点の `memory_reserved()` も `1024.0 MiB`、解放後は `0.0 MiB`）。

別プロセスの `uvicorn app:app` へ `inference`（`800ms` ダミー負荷）実行中に 5 件並列送信し、続けて `fail=true` 例外解放と復帰を `httpx` で実測した結果です（重複する 409 応答 5 件は集約）。

```text
[BURST #0]   POST /api/jobs/inference -> HTTP 200 elapsed=812.0ms hold_ms=796.0
[BURST #1-5] POST /api/jobs/inference|training (x5) -> HTTP 409 elapsed=0.0〜15.0ms
[FAIL]       POST /api/jobs/training (fail=true) -> HTTP 500 locked=False
[RECOVER]    POST /api/jobs/inference -> HTTP 200 hold_ms=171.0ms
```

---

## 3. 検証結果を疑似体験する実測ログ再生ビューア（`demo.html`）

合否確認は **`pytest` 11 件**と **`measure_real_vram.py`** が担当し、`demo.html` は `real_vram_log.jsonl` から VRAM 波形とイベントを再現する **体験・再生専用 HTML（API 非連動）** です。`test_guard.py` とも FastAPI の `/api/*` とも通信しないため、HTML ファイルをブラウザで直接開くだけで動作します。

外部 CDN・ビルド不要の単体 HTML とし、疑似実行ボタンや API 切替を省いた **ファイル選択（`<input type="file">`）＋「再生」「停止」ボタンのみの最小構成** に絞りました（ブラウザ仕様上ローカルファイルを自動読込できないためファイル選択欄を残しています）。再生時は上部ステータス＆累計カウンター、HTML5 Canvas の `nvidia_used_mib` 折れ線（待機/解放＝緑、確保中＝オレンジ、`409`＝赤スパイク、`500`＝破線）、下部イベントログが同期更新されます。

`real_vram_log.jsonl` 全 9 イベントを再生（`LOG REPLAY`）した画面です（`1280x1248` PNG / `191,643 bytes`）。

![動作確認画面](/images/vram-exclusive-guard-demo.png)

右上の `LOG REPLAY` バッジ、全 9 イベントのステータス集計（`200 OK: 6`〔待機・初期化・確保・解放の 6 計測ステップ〕 / `409 Conflict: 2` / `例外解放: 1`）、実測 VRAM 折れ線（`1293 → 1357 → 2381 → 1357 → 2381 → 1357 MiB`）・`409` 赤スパイク×2・`500` 破線・最小操作バー・下部ログが見切れなく収まり、モバイル幅 `375x812`（`scrollWidth=375 <= innerWidth=375`）でも横はみ出しゼロを確認済みです。

---

## 4. 検証環境と仕組みの再掲・まとめ

### 4-1. 検証環境と仕組み（再掲）

| 項目 | 内容 |
| :--- | :--- |
| **検証環境** | `NVIDIA GeForce GTX 1660 Ti`（VRAM 6GB / `6144 MiB`）、`PyTorch 2.1.2+cu121`、単一プロセス前提 |
| **排他ルール** | 先着 1 枠・使用中は `409 Conflict` 即時返却・`except BaseException`＋`finally`＋`run_id` 照合で例外解放 |
| **初回遅延回避** | `sys.modules.get("torch")` 参照で未読込経路での初回 `import torch`（21.36 秒）を回避 |
| **役割分担** | 合否確認：`pytest` 11 件＋`measure_real_vram.py` ／ 体験・再生：`demo.html`（API 非連動・JSONL 再生専用） |

### 4-2. 分かったこと・残る課題

- **分かったこと**：1024 MiB 確保中の `409` 拒否はユニット `0.056〜0.067 ms`、サーバー越し `0.0〜15.0 ms` で即応答。CUDA 初期化固定費は `+64 MiB`（`1293 → 1357 MiB`）、解放時間は `45.553〜49.764 ms`、`torch` 未読込時は `2.051 ms` で完了。なお例外時の VRAM 回収には、呼び出し側でテンソル参照を破棄（`del` や関数脱出）してから `hold()` を抜ける実装（`measure_real_vram.py` の `finally: del err_buf` 相当）が不可欠。
- **残る課題**：複数ワーカー・別プロセス構成への非対応、長時間ハングの強制中断・タイムアウト未実装、実モデル推論やブラウザ手動連続操作の長期耐久は未計測。

### 4-3. サンプル構成と `uv` 再現手順

サンプル一式（`guard.py` / `app.py` / `demo.html` / `test_guard.py` / `measure_real_vram.py` / `real_vram_log.jsonl` / `README.md` / `build_log.md`）は [samples/gpu-exclusive-guard](https://github.com/ica28004/zenn-articles/tree/main/samples/gpu-exclusive-guard) にあります。`demo.html` の再生確認はブラウザで直接開くだけで試せ、`uvicorn` 起動は `/api/jobs/*` の `409` 応答を HTTP で確認したい場合に使います（`GET /`・`/demo` からも同じ `demo.html` を配信）。

```bash
cd samples/gpu-exclusive-guard
# 1. 単体テスト（pytest 11件）
uv run --with fastapi --with httpx --with pytest pytest -v test_guard.py
# 2. FastAPI サーバー起動（/api/jobs/* の 409 検証用。/ と /demo で demo.html 配信）
uv run --with fastapi --with uvicorn uvicorn app:app --host 127.0.0.1 --port 8000
# 3. 実機 VRAM 計測と real_vram_log.jsonl 生成（CUDA 版 torch 環境向け）
python measure_real_vram.py
```

---

## 5. AI 活用の四苦八苦メモ

計画と実装・検証を分けながら AI と進めましたが、**最初に目的を明確に言語化しないと出力が大きくぶれる** ことを痛感しました。

### 5-1. 実データデバッグ用 HTML のつもりが「エミュレーター」になった話

一番四苦八苦したのは `demo.html` です。本当は **手元の実データ（VRAM 増減やロック遷移）を画面上でデバッグできる HTML** を作るつもりでしたが、その狙いを最初に明確な言葉で伝えきれなかった結果、疑似ボタンや API 切替でダミー挙動を動かす **エミュレーター** として仕上がってしまいました。

「テストの代わりなのか、実測確認の画面なのか」が曖昧なまま機能が増えたため軌道修正し、**合否確認は `pytest` 11 件と `measure_real_vram.py` に任せ、`demo.html` は実測 JSONL ログの再生ビューアへ割り切る** ことで最小構成（ファイル選択＋再生/停止のみ）へ落ち着けました。「何をするか」だけでなく「何をしないか」を最初に言語化しておく大切さを実感した実例です。

### 5-2. 協働できた点と人間側の調整

- **AI で自走・協働できた範囲**：`guard.py` / `app.py` / `demo.html` の切り出し実装、`pytest` 11 件と実サーバー負荷検証、初回 `import torch`（21.36 秒）遅延の特定と `sys.modules.get("torch")` 修正、実機計測スクリプト作成、ヘッドレスブラウザでの PC（1280px）/ モバイル（375px）画面確認と匿名化・文字コード検査。
- **人間側で調整した点**：① `demo.html` を再生ビューアへ割り切った点、② 疑似待機だけでなく実機 VRAM 計測を追加した点、③ 背景から追える構成へ組み替えた点、④ 公開前に `published: false` へ戻し手元で `uv` 再現と実測値を確かめた点。

### 5-3. 制作時間サマリー（`build_log.md` 実測値）

以下は **コマンド実行区間のみを合算した実測時間** です。人間の設計検討・方針見直し・PR／記事レビュー待機時間は未計測のため含んでいません（「30 分で全工程が終わった」わけではなく、試行錯誤の検討時間は別途かかっています）。

| フェーズ | 主な作業 | 実測所要時間 |
| :--- | :--- | :--- |
| **STEP 1**（コミット前） | 調査・設計〜実装・HTML・検証・文書（1〜5 小計） | **956秒（15分56秒）** |
| **STEP 2** | PR #1 マージ・初稿執筆・匿名化検証 | **57秒** |
| **STEP 3** | 初回画像撮影・公開反映・push | **115秒（1分55秒）** |
| **STEP 4** | 実機 GPU/VRAM 計測・スクショ再撮影・リライト | **226秒（3分46秒）** |
| **STEP 5** | JSONL 出力・`demo.html` LOG REPLAY 実装・再検証 | **343秒（5分43秒）** |
| **STEP 6** | `demo.html` 再生専用へ最小化・記事調整・再検証 | **107秒（1分47秒）** |
| **累計実測作業時間** | **STEP 1 コミット前 + STEP 2〜STEP 6** | **1804秒（30分04秒）** |
