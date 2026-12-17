---
title: "Claude Code のデスクトップに、残量のタコメーターを mod で作った"
emoji: "🏎️"
type: "tech"
topics: ["claudecode", "mod", "typescript", "gemini", "ui"]
published: true
---

## はじめに

Claude Code のデスクトップアプリ上で作業していると、「今、5 時間枠と週枠をどれだけ使っているか」「プロンプトキャッシュの残り時間はあと何分か」、そして併用している Google Antigravity CLI（Gemini）側の枠がどれくらい残っているかを、画面を切り替えずに一目で見たくなります。

本記事では、Claude Code デスクトップアプリの入力欄の上（`AbovePrompt`）に、Claude と Gemini の残量をタコメーター風に並べて表示する mod を AI と一緒に作った記録をまとめます。最初の 7 行縦積みから、フォントのガタつきや読めない点字ボタンなどの失敗を経て、点字ゲージ＋等幅固定幅の 3 行表示に落ち着くまでの変遷と、実装の要所・反省点までそのまま残します。

※ Claude / Claude Code は Anthropic の商標、Google / Gemini は Google の商標です。本記事の mod は個人の実験的な実装であり、各社とは関係ありません。

---

## 1. なぜ作ったか：リセット曜日のずれと、最小の道具で済ませる方針

動機はシンプルで、**Claude と Antigravity で週枠のリセット曜日がずれている**ことです（私の環境では Claude が金曜、Antigravity が月曜にリセットされます）。

両方を行き来して作業するとき、それぞれの残量が別の画面やコマンドの奥にあると、「もうすぐリセットされる側を使い切って、余裕のある側を温存する」という配分が感覚頼みになってしまいます。そこで、いつも目に入る Claude Code の入力欄のすぐ上に、次の 2 つを 1 か所へ集約することにしました。

- **Claude の残量**：5 時間枠（`5H`）、週枠（`WEEK`）、プロンプトキャッシュの残り時間（`CACHE`、1 時間保持の前提で最後の応答時刻から推定）
- **Gemini の残量**：Antigravity CLI（`agy usage --json`）から 10 分ごとに取得する `5H` と `WEEK`（読むだけで利用枠は消費しない）
- **よく使う操作ボタン**：状況確認、`/btw ` の入力補助、AI 間のメモ受け渡し、Gemini 残量の手動再読込、CLI 更新

作るにあたって意識したのは、ふだん自分のコードに添えている技術理念です。

> 技術は、万人の手に渡って触られてこそ真に進化する。
> 目先の金儲けや囲い込み、難解に見せかけた権威付けを排し、
> 誰でも手元のコンソールと最小のコードで確実に動かせる知恵を残すこと。
> かつてLinuxが世界のインフラを支える自由な翼になったように、
> このコードと知見が、現場で戦うすべての人々の力になることを願って。

道具と知見はできるだけ分かち合いたい一方で、生活を守るための線引き（非商用・出典明記など）ははっきりさせておく方針です。今回も既存 OSS のコードをそのまま持ち込むのではなく、**考え方だけを取り入れて最小のコードで自分で書く**形を選びました。

---

## 2. 見た目の変遷：7 行の縦積みから 3 行のタコメーターへ

最初から今の形になったわけではなく、実画面を見ながらかなりの回り道をしました。失敗も含めて順番に並べます。

| 段階 | 試したこと | 結果・気づき |
| :--- | :--- | :--- |
| 1 | 項目を 7 行で縦に積む | 情報は出るが縦の占有が大きく、右側がスカスカに空いた。 |
| 2 | 1 行化し、高さの違うブロック文字（`▁▂▃…█`）でタコメーター風にする | デスクトップ側のフォントでは文字の高さがそろわず、横並びがガタついた。 |
| 3 | 同じ高さの `▮` を並べ、色（オレンジ→黄→赤）で上げる形にする | 高さはそろったが、8 マス程度だと細かい増減が見えにくい。 |
| 4 | 既存 OSS を参考に、点字の目盛り（`⣀⣄⣤⣦⣶⣷⣿` の 7 段階 × 8 文字）へ変更 | 1 マスを 6 刻み（計 48 段階）で表せるため、数 % の小さな数字でも少し光る。 |
| 5 | ボタンのラベルも点字で描いた英字（3×4 ドット）にしてみる | かっこよさを狙ったが**純粋に読めなかった**。枠なしの英語＋記号（`◉ STATUS` 等）に戻した。 |
| 6 | 上下の段（`CLAUDE` と `GEMINI`）の列をそろえる | ゼロ埋めでは直らず、原因はプロポーショナルフォントだった。等幅指定（`mono`）＋固定幅＋非改行スペース＋右寄せで解決。 |
| 7 | メーターとボタンの間に区切り線を入れ、起動直後の空表示を防ぐ | 薄いオレンジ一色の `─` を入れ、`$.store` に最後の値を保持して起動直後・リセット直後も空にしないようにした。 |

結果として、情報量はそのままに **7 行から 3 行**（メーター 2 行＋ボタン 1 行、あいだに細い区切り線）まで圧縮できました。

### 変更前(7 行の縦積み)

![変更前:7 行の縦積み](/images/fuel-board-before.png)

### 変更後(3 行のタコメーター)

![変更後:点字の目盛りで 2 行+区切り線+ボタン](/images/fuel-board-after.png)

色のルールも用途で分けています。

- **CLAUDE**：通常オレンジ → 75% 域（7 マス目）から黄 → 87.5% 域（最後の 1 マス）で赤
- **CACHE**：緑（残り 10 分以下または期限切れで数値側を赤）
- **GEMINI**：青系（50% 未満は淡い青、50% 以上は濃い青）で、最後の 1 マス（満タン域）だけ赤

---

## 3. 実装の要点：点字ゲージ・等幅固定幅・最後の値の保持

mod 本体（TypeScript / TSX）は、`claude-code` から `atom`・`read`・`update` を読み込み、`session.start` / `session.measure` / `turn.complete` / `ui.render`（`component: 'AbovePrompt'`）にフックする構成です。画面部品は `$.ui.resolve(e)` から取り出した `Box`・`Button`・`Text` を使っています。

その中でも効いた 3 箇所を抜粋します。

### 3-1. 点字の目盛りを作る関数

1 マスを空きの `⣀` から満タンの `⣿` まで 7 段階（増分 6 ステップ）に分け、8 文字（`CELLS = 8`）で合計 48 段階のゲージにします。これにより、使用率 2〜3% のような小さい値でも左端の 1 マスが少し立ち上がります。

```tsx
const CELLS = 8
const BRAILLE = ['⣀', '⣄', '⣤', '⣦', '⣶', '⣷', '⣿']

const zoneColor = (p: number): string =>
  p >= 0.875 ? COLOR.danger : p >= 0.75 ? COLOR.amber : COLOR.accent

const geminiZone = (p: number): string =>
  p >= 0.875 ? COLOR.danger : p >= 0.5 ? '#5b9bf5' : COLOR.gemini

const tacho = (m: Meter, reset: string) => {
  const steps = Math.round(
    Math.max(0, Math.min(1, m.ratio)) * CELLS * (BRAILLE.length - 1),
  )
  const cellsJsx = Array.from({ length: CELLS }, (_, i) => {
    const lv = Math.max(
      0,
      Math.min(BRAILLE.length - 1, steps - i * (BRAILLE.length - 1)),
    )
    const pos = i / CELLS
    const color =
      lv === 0
        ? COLOR.track
        : m.key === 'cache'
          ? COLOR.cache
          : m.key.startsWith('agy:')
            ? geminiZone(pos)
            : zoneColor(pos)

    return <Text key={i} color={color}>{BRAILLE[lv]}</Text>
  })
  // ...
}
```

### 3-2. 等幅（`mono`）と固定幅・非改行スペースで上下をそろえる

プロポーショナルフォントのままだと、数字をゼロ埋めしても文字幅の違いで `CLAUDE` 行と `GEMINI` 行の `WEEK` 開始位置がずれます。行の `Box` に `mono` を付け、先頭ラベルと各列に文字数ベースの固定幅を割り当てた上で、数値の右寄せとリセット時刻の空白に非改行スペース（`\u00a0`）を使うことでピタッとそろいました。

区切り線の長さ `93` は、メーター行の最長幅（先頭 `7`＋隙間 `1`＋`5H` の `28`＋隙間 `1`＋`WEEK` の `36`＋隙間 `1`＋`CACHE` の `19`）に合わせた値です。

```tsx
const COL_W: Record<string, number | undefined> = { '5H': 28, WEEK: 36 }

// tacho の返り値
<Box key={m.key} flexDirection="row" gap={1} width={COL_W[m.label]}>
  <Text color={COLOR.muted}>{m.label}</Text>
  <Text>{cellsJsx}</Text>
  <Text color={m.isHot ? COLOR.danger : COLOR.ink} bold>
    {m.value.padStart(4, '\u00a0')}
  </Text>
  {reset ? <Text color={COLOR.muted}>›{reset.replace(' ', '\u00a0')}</Text> : null}
</Box>

// 行の配置と区切り線
<Box mono flexDirection="row" flexWrap="wrap" columnGap={1} rowGap={0} width="100%">
  <Box width={7}><Text color={COLOR.accent} bold>CLAUDE</Text></Box>
  {meters.map(m => tacho(m, resetOf(m.key, resets)))}
</Box>
<Box mono flexDirection="row" flexWrap="wrap" columnGap={1} rowGap={0} width="100%">
  <Box width={7}><Text color={COLOR.gemini} bold>GEMINI</Text></Box>
  {ag?.error ? <Text color={COLOR.muted}>— ({ag.error})</Text> : null}
  {agMeters.map(m => tacho(m, resetOf(m.key, agResets)))}
</Box>
<Box mono flexDirection="row" width="100%">
  <Text dimColor color={COLOR.accent}>{'─'.repeat(93)}</Text>
</Box>
```

ボタン行も同じく `mono` の行に入れ、各 `Button` に `plain` を指定して枠線を消しています。

### 3-3. `$.store` で最後の値を覚える

起動直後や枠のリセット直後は、レート制限の配列が空で返ってくることがあります。そのまま描画するとメーターごと消えてしまうため、`ccstatus` の「最後の値を覚える」考え方を取り入れ、値が取れたタイミングで `$.store.set` に保存し、空のときは `$.store.get` の前回値を出すようにしました。

```tsx
// 起動時（session.start）
const usage = await $.session.usage()
const firstLimits =
  usage.rateLimits.length > 0
    ? usage.rateLimits
    : (((await $.store.get('lastClaude')) as Limit[] | undefined) ?? [])

// 計測時（session.measure）
if (e.rateLimits.length > 0) await $.store.set('lastClaude', e.rateLimits)
const keptLimits =
  e.rateLimits.length > 0
    ? e.rateLimits
    : (((await $.store.get('lastClaude')) as Limit[] | undefined) ?? [])

// Gemini 側（readAgy）
if (s.limits.length > 0) {
  await $.store.set('lastAgy', s.limits)
} else {
  const kept = (await $.store.get('lastAgy')) as AgyLimit[] | undefined
  if (kept && kept.length > 0) s = { ...s, limits: kept }
}
```

---

## 4. Antigravity CLI の残量を「黒い窓なし」で読む

Gemini 側の残量は、`$.process.run` から 10 分おきに `agy usage --json` の結果を取り込んでいます。JSON の `command.data.groups` から `Gemini Models` を探し、`remaining_fraction` を使用率 `(1 - remaining_fraction) * 100` に変換して `5H`→`WEEK` の順に並べ替えています。

ここで Windows 特有の小さな罠がありました。`agy.exe` をそのまま定期実行すると、10 分ごとに黒いコンソール窓が一瞬出てしまうのです。原因は CLI の自動更新（`--bg-updater` が `cmd` を別窓で起動すること）でした。

対策として、Python 標準ライブラリだけの短い補助スクリプト（`agy_usage.py`）を間に挟み、mod からはコンソール窓を出さない `pythonw.exe` 経由で呼ぶ形にしました。

```python
import os, subprocess, sys

AGY = os.path.join(os.environ.get("LOCALAPPDATA", ""), "agy", "bin", "agy.exe")
try:
    env = dict(os.environ, AGY_CLI_DISABLE_AUTO_UPDATE="true")
    r = subprocess.run(
        [AGY, "usage", "--json"],
        capture_output=True,
        timeout=20,
        env=env,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    sys.stdout.buffer.write(r.stdout)
    sys.exit(r.returncode)
except Exception as e:
    sys.stderr.write(repr(e))
    sys.exit(1)
```

自動更新を環境変数で止めた代わりに、手動で更新したいときだけボタン行の `⟳ G-UPDATE` から更新用スクリプトを呼ぶ運用にしています。

---

## 5. 反省とまとめ：勘で直して 7〜8 往復した教訓

最終的に、Claude と Gemini の残量・キャッシュ・よく使う操作を 3 行＋細い区切り線に収めたタコメーターができあがりました。リセット曜日の違う 2 つの枠を同じ視界で見られるようになり、配分の判断がかなり楽になっています。

一方、今回のいちばんの反省点は**レイアウト調整の進め方**です。最初は列幅を計算せずに「このくらいだろう」と勘で直し、そのつどスクリーンショットを見て確認する作業を 7〜8 往復も繰り返してしまいました。

等幅の固定幅にしてしまえば、本来は最長の文字列（たとえば `WEEK`＋ゲージ 8 文字＋`100%`＋`›12/31 23:59`）から必要な文字数を先に足し算できる話でした。次からは「最長の表示から幅を計算し、手元で確かめてから画面を見比べる」手順を徹底しようと思います。

### 参考にした OSS（考え方のみ参照・コード非流用）

設計の参考にしたツールは以下の 3 つです。コードは持ち込まず、表現や状態保持の考え方だけを取り入れて自分で実装しました。

- [ccstatus](https://docs.rs/crate/ccstatus)（点字による目盛り表現、「最後の値を覚える」考え方）
- [Owloops/claude-powerline](https://github.com/Owloops/claude-powerline)（50% / 80% などのしきい値表現の考え方）
- [sirmalloc/ccstatusline](https://github.com/sirmalloc/ccstatusline)（ステータスライン構成の考え方）

---

AI と手作りの道具・動画の記録は [oikko.com](https://oikko.com) にまとめています。
