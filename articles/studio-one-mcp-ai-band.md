---
title: "コードを知らなくても曲はできた：弾いたギターにAIが伴奏とミックスをつけるStudio One MCP"
emoji: "🎸"
type: "tech"
topics: ["mcp", "python", "studioone", "midi", "windows"]
published: false
---

<!-- リポジトリ名は仮（https://github.com/ica28004/studio-one-midi-mcp は公開前の仮URL） -->

## はじめに

筆者はコードの名前を知りません。ギターを弾いて録音し、AI に「これに合わせてメロディアスなベースとドラムをつけて」と頼んだだけです。AI は録音からコード進行を聞き取って伴奏を作り、「ガレージっぽく 4 人に囲まれてる感じ」といったあいまいな言葉からミックスまで仕上げました。できた曲はショート動画として公開しています（7 章）。音楽に詳しくなくても、雰囲気を言葉にできれば曲は作れる。そのために作った道具と、使ってみた記録です。

Google Antigravity や Claude Code などの MCP クライアントから指示を出すと、Windows 11 上の PreSonus Studio One 6.6.4 Artist が再生・停止し、フェーダーやパン・Mute/Solo が動き、開いている曲のトラックやピークメーターを読み取って非破壊で `.song` のコピーまで編集できます。

本記事は、C 言語を主軸にしてきた筆者が AI と組み、仮想 MIDI（WinMM 直叩き）・双方向 JS ブリッジ・非破壊 `.song` 編集の 3 層に自己チェックを加えたローカル `stdio` MCP サーバー（`studio-one-midi` v0.3.0 / 全 21 ツール）を設計・検証した記録です。既存 OSS 4 件のソースコード調査から、実機疎通・`unittest` 33 件の通過までをまとめます。

※ Studio One は PreSonus（Fender）の商標です。本ソフトは非公式であり、PreSonus とは関係ありません。

---

## 1. なぜ作ったか：ギター録音から先を AI と一気通貫で回したかった

手元で録音したギターの WAV を基準に、Studio One 6.6.4 Artist 上で MODO DRUM や MODO BASS 2 用のドラム・ベース MIDI を配置し、アレンジからミキシング、鳴り方の確認までを AI エージェントと往復したいのが出発点でした。

まず既存の Studio One 向け OSS を調べましたが、macOS 前提や新しいエディション（Fender Studio Pro 8 等）向けの実装が多く、筆者の環境（Windows 11 x64 24H2 / Studio One 6.6.4 Artist）では無改修のまま動かない箇所が見つかりました。一方で、内部 JS API や `.song`（ZIP + XML + 独自バイナリ `.musicx` 等）の仕様をゼロから再発見するのは高コストです。

ここで判断の軸にしたのが、筆者が oikko.com のコードに添えている技術理念です。

> 技術は、万人の手に渡って触られてこそ真に進化する。
> 目先の金儲けや囲い込み、難解に見せかけた権威付けを排し、
> 誰でも手元のコンソールと最小のコードで確実に動かせる知恵を残すこと。
> かつてLinuxが世界のインフラを支える自由な翼になったように、
> このコードと知見が、現場で戦うすべての人々の力になることを願って。

「予算がなければ自分の手で作り、最小のコードで、どの端末でも確実に動かす」という考え方に沿い、土台となる第 1 層は Windows 標準の `winmm.dll` 直叩き・最小依存・`stdio` 専用で薄く自作しました。その上で、双方向読み取りやオフライン `.song` 編集には既存 OSS の実証済み設計を安全ラッパー越しに組み合わせる 3 層ハイブリッド構成を採っています。

---

## 2. AI との分担：人が決めたこと、AI がやったこと

筆者が AI をシステムに組み込む際は、いくつかの設計原則（P1〜P7）を置いています。分担の出発点は **P1（AI は部品の 1 つ）** です。DB やコード、OSS と並べて適材適所で選び、AI には「あいまいさの具体化」や反復作業を任せ、人間は目的・制約・安全境界の決定と実機での耳の確認に専念しました。

| 役割 | 担当内容 |
| :--- | :--- |
| **人間（筆者）** | 制作フローの目的定義、ハイブリッド 3 層構成の方針決定、安全制約の指定（`stdio` 限定・C++ 拡張なし・内蔵音源誤爆防止・非破壊 `.song` コピー）、Studio One 側の GUI 設定（`loopMIDI`・外部デバイス・`MIDI Learn`）、実機での再生音・UI 確認 |
| **AI** | 関連 OSS 4 件のソース精査と比較レポート作成、Python 各層モジュールの実装（WinMM `ctypes` バインディング・MCU/Control Link・JS ブリッジ・`.song` 互換シム・自己チェック）、`unittest` 33 件の作成、ループバック遅延・WAV 解析などの自己チェック実行 |

C 言語主体のエンジニアとしてレビューで重視したのは次の 3 点です。

1. **OS API 境界の型とサイズ**：64-bit Windows 上で `winmm.dll` を `ctypes` から呼ぶ以上、ハンドルを `ctypes.c_void_p` で明示し、全関数の `argtypes` / `restype` と構造体（`_MIDIOUTCAPSW` / `_MIDIINCAPSW`）を曖昧にしないこと。
2. **失敗時に壊さない境界**：起動時にポートが無くても落とさない、内蔵音源へ誤送信しない、`.song` は元ファイルと同一パスへの書き込みを拒否する。
3. **P6（自己検証は検証と認めない）の徹底**：AI は「コマンドを送ったから成功」と思い込みがちです。成果物は外から検証できる形で出す必要があるため、ループバック到達・WAV 音量・ウィンドウ状態・ライブ読み戻しの 4 系統で数値や実機状態を外から確かめる自己チェックを最初から組み込みました。

<!-- 要確認: AI とのやり取りで特に効いた判断や、制作にかかったおおよその時間感を追記するか検討 -->

---

## 3. 設計の要点：薄く・安全に・3 層で積む

全体は「第 1 層（仮想 MIDI）」「第 2 層（双方向 JS ブリッジ）」「第 3 層（非破壊 `.song` 編集）」の 3 層と、横断的に検証する「自己チェック」で構成しています。

```mermaid
flowchart TD
    Client["MCP クライアント (Antigravity / Claude Code 等)"] -- "stdio (JSON-RPC)" --> Server["studio-one-midi MCP サーバー (Python / mcp 2.3.0)"]
    Server --> L1["第1層: 仮想 MIDI (11ツール)"]
    Server --> L2["第2層: 双方向 JS ブリッジ (3ツール)"]
    Server --> L3["第3層: 非破壊 .song 編集 (4ツール)"]
    Server --> SC["自己チェック (3ツール)"]

    L1 -- "WinMM ctypes / S1-MCP & S1-CL" --> S1["Studio One 6.6.4 Artist"]
    L2 -- "メールボックス JSON + MIDI Note 119 ドアベル" --> S1
    L3 -- "新規コピー書出 + CRC32 検証" --> SongFile["コピー先 .song ファイル"]
    SC -- "MIDI ループバック / WAV 解析 / ウィンドウ検査" --> S1
```

### 3-1. `winmm.dll` 直叩きで依存を最小限にする

`python-rtmidi` や `mido` は環境によって C++ 拡張のビルドが絡みます。Studio One へ送るのは 3 バイトの Short Message が中心のため、Windows 標準の `winmm.dll` を `ctypes` で直接呼ぶ `WinMMBackend` を書きました。

外部依存は公式 Python MCP SDK（`mcp==2.3.0`、`pyproject.toml` は `mcp>=2.3.0` / `requires-python = ">=3.12"`）だけに絞り、`uv.lock` で固定（`uv add --no-build` で wheel のみ導入）しています。WinMM の `DWORD` へのパックも範囲検証込みで数行です。

```python
def pack_short_msg(status: int, data1: int, data2: int = 0) -> int:
    """Validate and pack a 3-byte MIDI channel message into a WinMM DWORD."""
    s = _require_midi_int(status, 0x80, 0xEF, "status")
    d1 = _require_midi_int(data1, 0, 127, "data1")
    d2 = _require_midi_int(data2, 0, 127, "data2")
    return s | (d1 << 8) | (d2 << 16)
```

`WinMMBackend` では `midiOutGetNumDevs` / `midiOutGetDevCapsW` / `midiOutOpen` / `midiOutShortMsg` / `midiOutClose` に加え、ループバック用の `midiInOpen` / `midiInStart` / `midiInStop` / `midiInReset` / `midiInClose` まで `argtypes`・`restype` を定義し、`threading.Lock` でハンドルを保護しています。

### 3-2. 制約はプロンプトではなくコードへ落とす（P3）

**P3（具体化できたら AI → ルール → コードへ置き換える）** に基づき、「内蔵音源に送らない」「元ファイルを壊さない」といった安全制約は AI へのお願いに留めず、すべて決定論的なコードで強制しています。

- **`stdio` 専用**：HTTP や OAuth 用ポートは開かず、標準入出力だけで通信します。
- **内蔵音源への誤爆防止**：`Microsoft GS Wavetable Synth` は `UNSAFE_PORT_NAMES` として既定で接続拒否（`allow_unsafe_synth=True` 明示時のみ許可）。ポート解決は「大文字小文字無視の完全一致 → 一意な部分一致」とし、複数候補はエラーで止めます。
- **遅延接続**：起動時にポートが無くてもプロセスを落とさず、環境変数または `s1_connect` 呼び出し時に接続します。
- **2 ポート同時保持**：`S1_MCP_MIDI_PORT`（`S1-MCP`）と `S1_MCP_CL_PORT`（`S1-CL`）を同時保持し、再生・ミキサー（MCU）と任意マクロ起動（Control Link）を干渉させずに併用します。

### 3-3. 部品間は入出力の約束だけでつなぐ（P7）

**P7（部品間は入出力の約束＝IF だけ）** を意識し、3 層と自己チェック（全 21 ツール）をツールごとの入出力仕様で疎結合に区切りました。内部の通信方式や既存 OSS 固有のクセは各層の内側で吸収し、上位のツール IF には漏らしません。

| 層 | ツール数 | 主なツールと役割 |
| :--- | :---: | :--- |
| **第 1 層：仮想 MIDI**<br>（MCU / Control Link） | 11 | `s1_list_midi_ports`, `s1_connect`, `s1_disconnect`, `s1_transport`（再生/停止/録音/サイクル/Undo/Redo 等）, `s1_set_fader`（Ch 1..8 / master、0..100%、14-bit Pitch Bend）, `s1_strip_button`（mute/solo/rec_arm/select）, `s1_pan`（V-Pot 相対 `-63..+63`）, `s1_bank`, `s1_function_key`（`F1..F8`, Note `54..61`）, `s1_send_cc`, `s1_trigger_control_link`（`pulse`/`on`/`off`） |
| **第 2 層：双方向 JS ブリッジ** | 3 | `s1_bridge_status`, `s1_bridge_call`（`ping`/`song`/`channels`/`tracks`/`editNotes` 等）, `s1_live_inspect`（開いている曲の状態とメーターを一括取得） |
| **第 3 層：非破壊 `.song` 編集** | 4 | `s1_song_inspect`（読取専用）, `s1_song_set_mixer`, `s1_song_import_midi`, `s1_song_edit_notes`（いずれも新規コピーへ出力＋CRC32 検証） |
| **自己チェック診断** | 3 | `s1_self_check_midi`（WinMM MIDI In/Out ループバック遅延計測）, `s1_analyze_wav`（標準ライブラリのみで WAV の無音・ピーク/RMS dBFS・クリップ検出・参照比較）, `s1_inspect_window`（Win32 `EnumWindows` + `PrintWindow` + 純 Python PNG 保存） |

第 2 層は内蔵 JS にソケット API が無い制約を踏まえ、メールボックス JSON（`request.json` / `response.json` / `status.json`）と MIDI Note 119 ドアベル通知を組み合わせています（20ms ポーリング / 150ms 再ドアベル、UTF-8 BOM 除去対応）。第 3 層は元 `.song` への上書きをコードで拒否し、新規コピー書き出し後に全 ZIP エントリの CRC32 を比較（`only_intended_changed`）します。

---

## 4. 既存 OSS との違い

実装前に Studio One 関連 OSS 4 件（いずれも MIT、本リポジトリ非同梱）のソースを解析しました。

| リポジトリ（ライセンス） | 実装言語・規模 | 参考にした点 | Windows + 6.6.4 Artist でそのまま使えなかった理由 |
| :--- | :--- | :--- | :--- |
| [NeanderthalMan/studio-one-mcp](https://github.com/NeanderthalMan/studio-one-mcp)（MIT） | Node.js 20+<br>79 ツール | メールボックス JSON＋MIDI Note 119 ドアベルの双方向ブリッジ設計、`User Devices` + `Extensions/*.edittasks` の 2 層構成 | 環境変数パス分割に `:` を使っており Windows の `C:\...` が分断される。既定 MIDI ポート名が `'IAC'` 固定。 |
| [b4blue/fender-studio-mcp](https://github.com/b4blue/fender-studio-mcp)（MIT） | Node.js 20+<br>63 ツール | Windows 向けパスバグ修正の実装例 | `<Timer interval="200">` によるポーリング化は Studio One 5/6 非対応のため 6.6.4 で効かない。音声取得が `Studio Pro.exe` 固定で `.song` 書き込みツールも削除されている。 |
| [tiwadara/StudioOneMcp](https://github.com/tiwadara/StudioOneMcp)（MIT） | Python 3.10+ | MCU マッピング定義（フェーダー 14-bit Pitch Bend、パン相対 CC、トランスポート等） | `rtmidi.MidiOut().open_virtual_port()` のみ呼ぶため、既存ポートへ `open_port()` が必要な Windows WinMM では起動即エラー。Windows キー送信も未実装、`MCPPadsDevice.js` に凍結メモあり。 |
| [halkawasemi/studio-one-file](https://github.com/halkawasemi/studio-one-file)（MIT） | Python 3.11+<br>51 ツール | 元ファイル上書き禁止・`"xb"` 排他書込・CRC32 比較（`only_intended_changed`）という安全設計 | Fender Studio Pro 8 向け検証であり、6.6.4 保存の `.musicx` に含まれる拍頭 `start=0` 省略ノートで失敗しうる。また MODO BASS 2 / MODO DRUM プリセット編集は非対応。 |

これを踏まえ、第 1 層は `winmm.dll` 直叩きで完全自前、第 2 層は `bridge.py` / `bridge_installer.py` により利用者が取得した `NeanderthalMan/studio-one-mcp` の `device/` を `--dry-run` 確認付きで配置、第 3 層は `halkawasemi/studio-one-file` を無改修でラップし `song_layer.py` 側に 6.6.4 互換シムを当てる構成としました。

---

## 5. セットアップと実機での動作確認

リポジトリ（仮）は [ica28004/studio-one-midi-mcp](https://github.com/ica28004/studio-one-midi-mcp) に置く予定です。Windows 11 24H2 + Studio One 6.6.4 Artist での手順は次の通りです。

### 5-1. 仮想 MIDI ポートと Studio One 側の設定

1. **仮想 MIDI ポートを 2 本作成**：`loopMIDI`（Windows 11 25H2 以降は Windows MIDI Services も可）で **`S1-MCP`** と **`S1-CL`** を作成し、追加直後はタスクトレイの **`Exit`** で終了→再起動しておきます（理由は後述）。
2. **外部デバイスを 2 つ登録（1 ポート 1 デバイス）**：`Studio One > オプション > 外部デバイス > 追加` から登録。ループ防止のため **`送信先` は必ず `なし`** にします。
   - **`Mackie > Control`**：`受信元 = S1-MCP` / `送信先 = なし`
   - **`新規コントロールサーフェス`**（任意名 `S1-CL`）：`受信元 = S1-CL` / `送信先 = なし`
3. **Control Link（`S1-CL`）への割り当て（必要時）**：ミキサー（`F3`）左端の **`外部`** → **`S1-CL`** で **`MIDI Learn` ON（青）** にして `s1_send_cc` 等を送り、ON のままノブの `CC` ラベル付近を左クリックして「ボタン（押す/離す）」等へ変更。その後 `MIDI Learn` OFF で右クリック →「コマンドを割り当て...」を選びます。

### 5-2. MCP クライアント設定例

Antigravity・Claude Code・Claude Desktop 等の `mcpServers` に追加します（`<作業フォルダ>` は配置先に読み替え）。

```json
{
  "mcpServers": {
    "studio-one-midi": {
      "command": "<作業フォルダ>/.venv/Scripts/python.exe",
      "args": ["<作業フォルダ>/run_s1_mcp.py"],
      "cwd": "<作業フォルダ>",
      "env": {
        "S1_MCP_MIDI_PORT": "S1-MCP",
        "S1_MCP_CL_PORT": "S1-CL"
      }
    }
  }
}
```

第 2 層の JS ブリッジはドライラン確認後に配置します。

```powershell
<作業フォルダ>\.venv\Scripts\python.exe <作業フォルダ>\scripts\setup_bridge.py --dry-run
# 問題なければ --install で配置
```

### 5-3. テスト結果と実機確認の記録

単体テストと実サブプロセス `stdio` 結合テストは `unittest` で実行できます。

```powershell
<作業フォルダ>\.venv\Scripts\python.exe -m unittest discover -s <作業フォルダ>\tests -v
```

| 検証項目 | 実測結果 |
| :--- | :--- |
| **自動テストスイート** | `unittest` **33 件すべて OK（2.966s）**（6.6.4 `start=0` 省略ノート回帰テスト含む） |
| **第 1 層：MCU (`S1-MCP`)** | `play` / `stop`（再生音を確認）、`cycle`、Ch1 `mute` / `solo`、Ch1 フェーダー（30% → 75%）、Ch1 パン（±20）の動作を確認 |
| **第 1 層：Control Link (`S1-CL`)** | `MIDI Learn` で `CC 20` に再生開始を割り当て、`S1-CL` 送信で再生開始 → 2 秒後に `S1-MCP` の `stop` で停止を確認 |
| **第 2 層：JS ブリッジ** | `song` / `tracks` / `notes` / `channels` / `meters` のライブ読み取り、`setChannel`（mute `0→1→0`）、`EditTasks`（`editNotes` 半音上げ 18 ノート → `undo` で完全復元）を通過 |
| **第 3 層：非破壊 `.song` 編集** | 6.6.4 実機保存の `.song`（144,748 bytes / 32 entries）から新規コピーを作成し、`song_set_mixer`、`song_import_midi`（ドラム MIDI 94 ノート取り込み）、`song_edit_notes`（69→70 ノート追加）すべて `only_intended_changed: true` で CRC32 検証通過 |
| **自己チェック：MIDI ループバック** | `s1_self_check_midi` で実測：`S1-MCP` `matched=true`（`0.58 ms`）、`S1-CL` `matched=true`（`0.55 ms`） |
| **自己チェック：WAV 音響解析** | `s1_analyze_wav` で手元ギター WAV を計測：44.1kHz / 1ch / 16-bit / 17.778s / Peak `-6.85 dBFS` / RMS `-25.46 dBFS` / クリップ 0 |

---

## 6. はまった所（実機で見つけた 4 つの罠）

### 6-1. `loopMIDI` にポートを後から追加した直後は送信が空振りする

Windows 11 24H2 で `loopMIDI` 起動中に 2 本目（`S1-CL`）を追加した直後、一覧には見えているのに送信が空振りしました。タスクトレイの **`Exit`** で完全終了・再起動したところ、以降は `0.55〜0.58 ms` で確実に到達するようになりました。

### 6-2. Studio One 6.6.4 の `.musicx` は拍頭（`start=0`）の `"start"` キーを省略する

6.6.4 保存の実 `.song` を読むと、拍頭（`start=0`）ノートの辞書に `"start"` キーが無い箇所がありました（69 ノート中 2 件）。元 OSS は編集せず、`song_layer.py` のインポート時に 1 回だけ適用する互換シム（欠落時は `0.0`、ソートは `event.get("start", 0.0)`）と回帰テストで吸収しました。

### 6-3. Control Link でノブをボタンに変える UI 操作の順序

初回 CC 学習時は「ノブ」になるため、コマンド割り当てには次の順序が必要です。

- **`MIDI Learn` ON の間**にノブの `CC` ラベル付近を**左クリック**し、「ボタン（押す/離す）」または「ボタン（オン/オフ）」へ変更する。
- **`MIDI Learn` OFF に戻してから**ボタンを**右クリック**し、「コマンドを割り当て...」を選ぶ。

送信側も種別に合わせて `s1_trigger_control_link` を使い分けます（「押す/離す」は `mode="pulse"` で `127→0`、「オン/オフ」は `mode="on"` / `"off"`）。

### 6-4. Studio One 内蔵 JS ブリッジ特有のクセ

- `Host.IO.createTextFile` は非アトミックかつ先頭に UTF-8 BOM（`\uFEFF`）を付けるため、Python 側での BOM 除去とパースリトライが必須。
- Studio One 5/6 は Surface `<Timer>` 非対応のため、MIDI Note 119 ドアベル通知で `paramChanged` を発火させる必要がある。
- JS 内で未捕捉例外を投げるとモーダルダイアログ（`Scripting Error`）で止まるため、戻り値 JSON でエラーを返す設計が欠かせない。

---

## 7. 実際に使ってみた：AI が組んだドラムとベースで 2 曲作り、ショート動画にした

道具を作って終わりにせず、この MCP サーバー経由で AI にミックスまで任せて 2 曲を仕上げ、YouTube ショートとして公開しました。

### 7-1. 分担

| 工程 | 担当 |
|---|---|
| ギター（2 本） | 筆者が弾いて録音 |
| ドラム・ベースの MIDI | NEON 先生（Google Antigravity 上の Gemini 4 Neon）が生成 |
| エフェクトの挿入（JUNO-60 系コーラスなど一部） | 筆者が手で挿した（AI に「手で入れた方がいいものがあれば言って」と聞いてから） |
| 数値の調整（音量・パン・リバーブ・ディレイ） | AI が MCP 経由で Studio One を操作 |
| 映像 | Google Flow で生成 |

### 7-2. Garage Neon（ミックス：NEON 先生）

始まりは、筆者がギターを弾いて録音し、「これに合わせてメロディアスなベースとドラムをつけて」と頼んだことだけです。筆者自身は弾いたコードの名前を知りません。NEON 先生は録音からコード進行（A5 → E5 → C5 → G5、8 小節・152 BPM）を自分で聞き取り、それに合わせて 8 ビートのドラム（MODO DRUM 用・121 ノート）と、歌うように動くベース（MODO BASS 2 用・49 ノート）の MIDI を生成スクリプトごと作りました。AI は音を耳で聞けません。代わりに、作ったドラムとベースを簡易シンセで鳴らしてギターの実音と重ねた波形を自分で生成し、数値で調べてリズムとコードの噛み合いを確かめ、SMF として読み直して小節数とテンポも確認しています。

ミックスの指示は、数値ではなくあいまいな言葉です。

- 「もう一個ギター乗せた。全体バランスとって、空間系とパンとか調整して」
  → マスターが +1.26 dBFS でクリップし、リードギターがバッキングより約 7 dB 大きい状態を読み取り、フェーダー・パン・Room Reverb・Beat Delay を調整してヘッドルーム -5.2 dBFS に整えた。
- 「なんだろー、ガレージっぽく 4 人に囲まれてる感じ出してみて」
  → ドラム L12・ベース R18・リード L62・バッキング R62 の立ち位置に組み直し、Room Reverb の distance を 0.89 → 0.32〜0.37（近く）、population を 0.50 → 0.00、damping を 10〜12%（硬い壁の反射）に変えた。出力の実測は -4.8 / -4.9 dBFS でクリップなし。

設定値はすべて MCP で読み直して確かめています。ただし「囲まれている感じ」が耳でそう聞こえるかは、AI には確かめられません。最後の判断は人の耳です。

### 7-3. HELLBLOOM（ミックス：Claude）

もう 1 曲は、同じ MCP サーバーを Claude Code から使ってミックスしました。ここでも指示は「ベースを太く、芯に届く感じに」「少し後ろに」といった言葉です。Claude は音を聞けないため、ピークメーターの数値だけを手がかりに合わせました。

途中で見つけた罠が 2 つあります。

- **パンの値の向き**：この環境では値が 0.5 より大きいと左に振れた。直感と逆なので、読み直しで確かめるまで逆に動かしていた。
- **メーターは瞬間値**：一度読んだだけでは判断できず、何度か読んで幅で見る必要があった。

また、ミックスダウンの書き出しは MCP からダイアログを開けますが、ダイアログが閉じるまで橋渡しが止まります。最初の書き出しはモノラルになっていて、ダイアログで「ステレオ」を選び直して出し直しました（8 章の「MIDI 外の GUI 操作」のとおり、ここはまだ人の手が要ります）。

### 7-4. できた動画

- Garage Neon ― 152 BPM Night Rider：https://youtube.com/shorts/REMHbMBMgKg
- HELLBLOOM ― Voltage from the Inferno：https://youtube.com/shorts/DeJZr6gojX0

どちらも AI 使用の表示をつけ、説明欄に分担（ギター：人間／曲：NEON 先生と共作／ミックス：AI／映像：Google Flow）を書いています。

---

## 8. まとめと残る確認事項

最小のコードと依存で確実に動く WinMM 直叩きの第 1 層を土台に、AI は部品として扱い（P1）、確定した制約はコードへ落とし（P3）、部品間を IF で区切り（P7）、外から検証する自己チェック（P6）を組み合わせることで、Windows 11 + Studio One 6.6.4 Artist を安全に扱える 21 ツールの MCP サーバーを形にできました。

現時点で未確認・未完了の項目は次の通りです。

- **第 3 層出力 `.song` の DAW 実機再生確認（未確認）**：新規コピーへの編集・CRC32 検証（`only_intended_changed: true`）・再読込までは通過していますが、生成コピーを Studio One 6.6.4 実機で開いて音を鳴らす確認は未実施です。
- **稼働中 MCP サーバーへの最新 3 修正の反映**：`s1_live_inspect` の `tracks` 対応、`s1_inspect_window` の `Studio One.exe` 限定フィルタ、`song_layer.py` の 6.6.4 `start=0` 互換シムは単体テストとローカル Python で確認済みで、常駐サーバーへはクライアント再起動時に反映されます。
- **MIDI 外の GUI 操作**：`Ctrl+E` のミックスダウン書き出しダイアログなど MIDI で完結しない操作はスコープ外です。

### ライセンスと参考 OSS

- 本ツール（リポジトリ仮：[ica28004/studio-one-midi-mcp](https://github.com/ica28004/studio-one-midi-mcp)）は MIT ライセンスで公開予定です。
- 参考にした以下の OSS はいずれも MIT ライセンスであり、本リポジトリには同梱していません。
  - [NeanderthalMan/studio-one-mcp](https://github.com/NeanderthalMan/studio-one-mcp)
  - [b4blue/fender-studio-mcp](https://github.com/b4blue/fender-studio-mcp)
  - [tiwadara/StudioOneMcp](https://github.com/tiwadara/StudioOneMcp)
  - [halkawasemi/studio-one-file](https://github.com/halkawasemi/studio-one-file)
- Studio One は PreSonus（Fender）の商標です。本ソフトは非公式であり、PreSonus とは関係ありません。

---

AI と手作りの道具・動画の記録は [oikko.com](https://oikko.com) にまとめています。
