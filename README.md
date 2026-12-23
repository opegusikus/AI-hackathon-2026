# うなぎつなぎ Unagi Tsunagi — 日本のコールセンター向けAI一次対応

**日本語** | [English](README_en.md)

<!-- TODO(Stage 8): 本物のデモGIFに差し替える -->
![Tsunagi demo](https://youtu.be/T6a6gYo-jQk)

行列が長いとき、または営業時間外のとき、電話はつなぎに転送されます。つなぎは日本語で
応対し、お客様のご要望を理解し、FAQで答えられるものはその場で解決します。それ以外は
**構造化された引き継ぎカード**を作成し、人間のオペレーターが「すべてを把握した状態で」
折り返せるようにします。**失注防止** — オペレーターの置き換えではありません。

**設計思想(絶対厳守): AIは受け取り、取り次ぐ。決して後戻りできない操作はしない。**
注文の確定なし、契約のキャンセルなし、記録の変更なし。すべての状態変更は人間を通します。
これはセキュリティの物語であり、同時に営業の物語でもあります。

ターン制(約2〜3秒)、ブラウザを通話経路として利用 — これは意図的な選択です。各パイプ
ライン段階に異なるモデルを割り当てられ、そこから**実測のコスト削減**が生まれます。

## アーキテクチャ

**OrcaRouter がルーティング層です。** すべてのLLM呼び出しは、`base_url` を
`https://api.orcarouter.ai/v1` に変えた OpenAI SDK 経由の単一 `call_llm` ラッパーを
通ります。各段階は「十分な品質で最も安いモデル」を要求します — 鍵は一つ、請求も一つ、
価格は `/v1/models` からライブ取得(ハードコードなし)。

```mermaid
flowchart LR
    Caller[["📞 お客様 (ブラウザのマイク)"]] -->|WAV| API[FastAPI /api/turn]
    API --> ASR
    subgraph Pipeline["パイプライン"]
      ASR["transcribe · intent<br/>gemini-2.5-flash · flash-lite"] --> GUARD["guard<br/>qwen3.7-flash · 推論最小"]
      GUARD -->|BLOCK| REFUSE["定型のお断り<br/>(replyを省略 — より安価)"]
      GUARD -->|ALLOW| RET["retrieve<br/>text-embedding-3-small"]
      RET -->|コサイン類似度 ≥ 0.85| DIRECT["FAQ回答<br/>(LLM不使用, $0)"]
      RET -->|それ以外| REPLY["reply<br/>gemini-2.5-flash-lite"]
      RET -->|該当なし / 手続き系| ESC["エスカレーション + 情報収集"]
      DIRECT --> TTS
      REPLY --> TTS
      ESC --> TTS["tts<br/>gpt-4o-mini-tts"]
    end
    TTS -->|音声 + トレース + コスト| API
    API -->|通話終了時| BRIEF["briefing<br/>claude-sonnet-5 → 引き継ぎカード"]
    ASR -.毎回.-> LEDGER[("SQLite コスト台帳")]
    GUARD -.-> LEDGER
    RET -.-> LEDGER
    REPLY -.-> LEDGER
    TTS -.-> LEDGER
    BRIEF -.-> LEDGER
```

| 段階 | モデル | この階層を選ぶ理由 |
|---|---|---|
| `transcribe` | `google/gemini-2.5-flash` | 音声→忠実な文字起こし。実際の声で正確(flash-liteは聞き間違える。専用STTはOrcaRouterに無し) |
| `intent` | `google/gemini-2.5-flash-lite` | テキストから意図+スロットを分類。安価・音声不要・メニューバイアス無し |
| `guard` | `qwen/qwen3.7-flash`(`reasoning_effort="minimal"`) | インジェクション検査。BLOCK時はreplyを省略 → 回答より安い |
| `retrieve` | `openai/text-embedding-3-small` | コサイン類似度でFAQ照合。ほぼ無料 |
| `reply` | `google/gemini-2.5-flash-lite` | 丁寧な敬語の応答、推論の無駄なし(高確度FAQは省略) |
| `tts` | `openai/gpt-4o-mini-tts` | 音声出力(Gemini TTSはOrcaRouter経由で利用不可) |
| `briefing` | `anthropic/claude-sonnet-5` | 通話ごとに1回 — 品質が効く箇所に。引き継ぎカード生成 |

フェイルオーバー: 会話系の各段階は**別プロバイダー**のモデルで一度だけ再試行します(Googleの上流障害でもターンが落ちないように)。transcribeは`openai/gpt-audio-1.5`(テキスト出力のみ)、intentは`qwen/qwen3.7-flash`、replyは`openai/gpt-4o-mini`です。

## 実測コスト

同じ10件の録音発話を、素朴な `orcarouter/auto` と明示的な階層化とで比較。
手法と段階別の内訳: [`docs/experiment_results.md`](docs/experiment_results.md)。

| モード | コスト/ターン | 推論トークン |
|---|--:|--:|
| 素朴な `orcarouter/auto` | $0.002423(¥0.38) | 8,034 |
| **明示的な階層化** | **$0.000845(¥0.13)** | **2,465** |

**65%削減(2.9倍安い)、推論トークン 8,034 → 2,465** — 同じ10発話で。autoは全段階
(文字起こしも含む)を大きな推論モデルに振り分けますが、明示的な階層化は「聞き取り」
という肝心な所だけ精度に投資し(gemini-2.5-flashの文字起こし)、他は安価に保ちます
(FAQ直接応答・推論最小のguard)。(単一ターンあたり。実際の通話ではターン数と
`claude-sonnet-5` の引き継ぎ生成1回が加わります。)

同じ3分間で、1通話あたり約¥8 対 オペレーター人件費 約¥100 — つなぎは人員ではなく
「あふれた分の対応能力」を置き換えます。

## セキュリティ(機密データを預けられる設計か)

- **境界ルール** — AIは確定・キャンセル・変更・約束を一切しません。受け取り、取り次ぐ
  だけです。これにより「エージェントが騙されてXをした」というリスク群を丸ごと消します。
  即時キャンセルを迫られても、確定ではなく引き継ぎになります(強制 + テスト済み)。
- **プロンプトインジェクション対策** — reply前に安価なqwen検査を実行。BLOCK時は定型の
  お断りを返し、高価な呼び出しを省略します(**ブロック経路の方が安い** — #7と#6を結ぶ)。
- **DB書き込み前のPIIマスキング** — 電話番号(発話の「の」/空白区切りも)、郵便番号、
  カード番号相当の数字列、メールアドレス。生の音声は保持しません。
- **予算上限** — `.env` から通話ごと・1日ごとのUSD/ターン上限。無制限のエージェント
  ループは denial-of-wallet 脆弱性です。

## セットアップ

Python 3.11+ と OrcaRouter の APIキーが必要です。

```bash
cp .env.example .env          # ORCAROUTER_API_KEY を貼り付ける
pip install -r requirements.txt
uvicorn app.main:app          # http://127.0.0.1:8000 を開く
```

初回呼び出しが遅くならないよう、起動時にモデルをウォームアップします(`WARMUP=0` で無効化)。
テストは `python -m pytest tests/` で実行します。

## 今後の展望

**オペレーター空き時のウォームトランスファー。** 通話中にオペレーターの手が空いても、
つなぎは会話を中断しません。今のやり取りを終え、未解決であれば**収集済みのカード
(お名前・意図・スロット)ごと**引き継ぎます。オペレーターはすべてを把握した状態で
話し始め、お客様は二度説明しません。
「途中で切り替えるのではなく、AIが集めた情報ごと引き継ぎます。」

---

_AI HACK 2026 のために構築。OrcaRouter が全体のルーティング層です。_
