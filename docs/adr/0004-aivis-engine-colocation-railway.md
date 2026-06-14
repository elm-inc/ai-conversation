# ADR-0004: セルフホスト TTS (AivisSpeech) は worker と同一ホストに同居し Railway でホストする

## ステータス

採択 (2026-06-14)

[ADR-0003](0003-pipecat-cloud-pipeline.md)（ホスティング = Pipecat Cloud）を **AivisSpeech 音声経路に限って拡張・部分 supersede** する。
ElevenLabs 経路の本番「あい」(人↔AI) は引き続き Pipecat Cloud でよい（本 ADR は AivisSpeech を鳴らす経路の配置のみを決める）。

## 文脈

[japanese-tts-optimization.md](../design/japanese-tts-optimization.md) の P3 (AIC-14) で、本番/LIVE デュオの TTS を
**セルフホストの AivisSpeech Engine**（Style-Bert-VITS2/ONNX、VOICEVOX 互換 HTTP `:10101`、LGPL）に切り替える。
`bot.py` 側のコード（`TTS_ENGINE=aivis` factory・`AIVIS_*` env・話者別 ID・ElevenLabs フォールバック・エントリポイント）は実装済みで、
**残る論点は「エンジンをどこで・どう動かすか」= デプロイ配置**（設計 §10 Open-Q1 / §11）だった。

調査で判明した制約（2026-06-14, 出典は japanese-tts-optimization.md §11 と外部一次情報）:

| 観点 | Pipecat Cloud (既存ホスト) | AivisSpeech Engine |
|---|---|---|
| CPU/アーキ | **ARM64 のみ・CPU のみ・GPU 無し** | 公式 Docker は **x86_64**（arm64 ビルド無し/未確認）、CPU 可・任意で CUDA |
| プロセス | 単一プロセス（`bot()` 固定。サイドカー未サポートの公算大） | 独立 HTTP サーバプロセスを専有したい |
| フットプリント | — | ~900MB(モデル込) + RAM 1.5GB、初回起動は数分（モデル DL） |

設計 §11 の前提:「**worker と AivisSpeech Engine を同一ホストに同居**させ localhost(`:10101`) で叩く（WAN ゼロ・AGPL 非伝播）」。
**WAN 越し遠隔 TTS（§11 案 C）は TTFA 超過と可用性低下でレッドチームが却下済み**。

→ **Pipecat Cloud はアーキ不一致（ARM64×x86_64）+ CPU-only + 単一プロセスでエンジンを同居できない**。
設計 §11 を守る（＝同居・WAN ゼロ）には、**worker を Pipecat Cloud の外（x86_64 ホスト）に出してエンジンと同居させる**（§11 案 B）しかない。

## 決定

- **AivisSpeech 経路（LIVE デュオ含む）は、Pipecat worker と AivisSpeech Engine を同一 Railway プロジェクト・同一リージョンに同居させてホストする。**
  - **実装は同一プロジェクトの 2 サービス**（engine = 公式イメージ `ghcr.io/aivis-project/aivisspeech-engine:cpu-latest` + **bind を IPv6 `::` に変える 2 行の子 Dockerfile**（`Dockerfile.engine`）/ worker = 本リポの custom イメージ）。worker は **private network `aivis-engine.railway.internal:10101`** で VOICEVOX 互換 API を叩く（リージョン内 ~ms ≒ WAN ゼロ）。
  - **bind override が必要な理由**: 公式 CMD は `--host 0.0.0.0`（IPv4 のみ）だが、Railway の private network は **IPv6（`*.railway.internal`）** のため `::` で listen させないと到達できない。entrypoint（モデル準備）は継承する。
  - **単一コンテナ多重プロセス（engine+worker を 1 イメージ）は採らない**。supervisord/起動順/相互死活の脆さ（レッドチーム指摘 #2/#5）と、エンジン公式イメージを無改造で使える利点から 2 サービスを選ぶ。`localhost` → `*.railway.internal` のレイテンシ差は無視できる。
  - **メディアは引き続き Daily**（worker は outbound で Daily ルームに参加、聴衆は listen で join）。Railway の UDP ingress 弱点は **worker が outbound 参加なので無関係**（ADR-0003 と整合）。
  - **`aiconv`（L0 正規化 / VoicevoxClient）をイメージに同梱**する（現状 Dockerfile では未同梱 → 同梱が必須）。
  - **GPU は使わない**（Railway は CPU のみ）。AivisSpeech CPU の TTFA は 285–545ms。**「2 体の議論を聴く」用途は人間の待ち時間が無い**ため許容。`bot.py` の FILLER と **ElevenLabs フォールバック**で間と障害を吸収する。
  - **モデルはイメージに焼く or 永続ボリュームで固定**し、初回数分の DL を本番起動から外す（設計 §14）。
- **Pipecat Cloud は ElevenLabs 経路の本番「あい」(人↔AI) 用として維持**する（本 ADR は置換しない）。
- ロールバック: `TTS_ENGINE=elevenlabs` で即時に全 ElevenLabs へ戻せる（フォールバックと同経路、設計 §14）。

## 理由

- **設計 §11 の「同居・WAN ゼロ」を満たす唯一の現実解**。Pipecat Cloud はエンジンを同居できず、遠隔 TTS（案 C）は却下済み。
- **Daily を介すので Railway の UDP ingress 制約は無関係**（worker は outbound 参加）。ADR-0003 が Daily を選んだ理由がそのまま効く。
- **コード資産をそのまま流用**: `bot.py` の AivisSpeech factory・フォールバック・話者別 ID・`run_live_duo` は実装済み。新規は「配置（梱包・起動・同梱）」のみ。
- **可搬性**: Railway はマネージド PaaS で x86_64・任意プロセス起動・RAM 設定が容易。将来 GPU が要れば同じイメージを GPU ホスト（Runpod 等）へ移せる。
- **LGPL 非伝播を維持**: エンジンは外部 HTTP プロセスのまま（in-process 取り込みなし）。

## 検討した代替案

### 案 A: Pipecat Cloud コンテナにエンジンをサイドカー同梱
- Pros: 既存ホスト維持・WAN ゼロ。
- Cons: **ARM64 のみ ×（エンジンは x86_64）/ CPU-only / 単一プロセス（サイドカー未サポート公算）/ イメージ肥大・コールド数分**。
- 不採用理由: アーキ不一致と単一プロセス制約で**実質ブロック**。

### 案 C: Pipecat Cloud worker + 別ホストのエンジンを WAN 越し（`AIVIS_URL`）
- Pros: 既存構成の最小変更。
- Cons: 毎合成で WAN 往復 +50–100ms（TTFA<300ms 崩壊）・engine ホスト障害で無音化（自前回線依存）。
- 不採用理由: 設計 §11 がレイテンシ/可用性で**却下済み**（ElevenLabs フォールバックで一部緩和されるが本筋でない）。

### Railway 2 サービス（engine サービス + worker サービスを private network で接続）
- Pros: スケール独立・関心分離。
- Cons: **localhost ではなく private net 越し**（同一 region でも数 ms 〜のホップ・接続管理増）。設計の「同居 localhost」から外れる。
- 不採用理由: 真の同居（1 box・localhost）を選ぶ。スケール要件が出たら再検討。

### 自前 GPU ホスト（Runpod 等）に worker+engine 同居
- Pros: GPU で TTFA<300ms・既存 GPU 資産活用。
- Cons: マネージドでなく運用負荷増・公開/接続経路の自前化。
- 不採用理由: まずはマネージド (Railway/CPU) で立ち上げ、GPU が要る局面で移設（同一イメージで可搬）。

## 帰結

### Pros
- 本物の AivisSpeech 音声をクラウドで・低レイテンシ（localhost 同居）で出せる。AIC-14 を実配置として完遂。
- メディアは Daily に委譲し、配信・スケール・ブラウザ全二重は枯れた経路を流用。
- `TTS_ENGINE` / フォールバックで ElevenLabs へ即ロールバック可能。

### Cons / リスク
- **Railway は CPU のみ → GPU の <300ms 経路は無い**（CPU 285–545ms 前提。デュオ用途で許容、filler/fallback で吸収）。
- **マルチプロセス・コンテナ**（engine + worker）→ 起動順・ヘルスチェック・プロセス監視を起動スクリプトで持つ必要（どちらか落ちたら全体を落として再起動）。
- **イメージ/モデル**: モデルを焼くとイメージ肥大、ボリュームにすると初回 warm 手順が要る。RAM ≥1.5GB の有料プランが要る。
- **CPU 上で 2 体ぶんの STT+LLM+TTS** → 同時合成の競合で TTFA がさらに伸びうる（観測 §13 で監視、必要なら逐次化 or GPU 移設）。

### 実機検証 / 将来の検討事項
- 起動スクリプトのヘルスチェック（`:10101/version`）と、engine/worker いずれか死亡時の fail-fast 再起動。
- モデルの焼き込み or ボリューム固定（コールドスタート短縮、設計 §14）。
- TTFA / フォールバック発火率の観測（設計 §13）を Railway ログで可視化。
- レイテンシが要件化したら GPU ホスト（Runpod 等）へ同一イメージで移設。

### 関連 ADR / 設計
- [ADR-0003](0003-pipecat-cloud-pipeline.md)（Pipecat Cloud + Daily。本 ADR が AivisSpeech 経路を拡張）
- [japanese-tts-optimization.md](../design/japanese-tts-optimization.md) §11（トポロジ）/ §13（観測）/ §14（デプロイ・ロールバック）/ §15（ライセンス）

## レッドチーム反映 (DeepSeek-R1, 2026-06-14)

異種ベンダー (DeepSeek-R1) のレッドチームを実施し、妥当な指摘を以下のとおり設計に取り込む (Claude の反証込み)。

### 採用 (実装に必須)
1. **暴走課金ガード (Critical)** — デュオが止まらず LLM/STT/Daily/CPU が無限課金する懸念。
   → **既に `LIVE_MAX_S` (既定 300s) で各セッションを安全打ち切り** (`bot.py:763,936` 「聴衆ゼロでも暴走しない安全打ち切り」)。
   デプロイでは (a) `LIVE_MAX_S` を明示設定、(b) **min_agents=0 / 常時 warm にしない**、(c) 起動はオンデマンド (cron or 手動)、で多重防護する。指摘の核心はコード側で既に解決済み。
2. **プロセス相互死活 (Critical)** — naive な shell `wait`/`if` は SIGKILL を取りこぼす。
   → **`wait -n` + trap でどちらかの子プロセス終了時にコンテナごと fail-fast**（Railway が再起動）。engine 死 → worker が `:10101` 不通 → ElevenLabs フォールバックで無音は回避しつつ、コンテナは健全側も含め再起動する。
3. **メモリ/CPU 競合 (Critical)** — engine 1.5GB + モデル + worker + 2 体ぶん STT/LLM/TTS を 1 box CPU に同居 → OOM・starvation。
   → **RAM ≥4GB / ≥2 vCPU プランを要件化** (安価プランでは不足)。**デュオは barge-in 無効のターン逐次**にして同時 TTS 合成を避ける。CPU 競合は §13 観測で監視し、超過なら GPU ホスト移設。
4. **モデルのコールドスタート/肥大 (Critical)** — 初回モデル DL は数分。
   → **モデルをイメージに焼き込み** (起動時 DL を排除)。イメージは大きくなるが起動は確定的。
5. **モデルライセンス (High)** — コハク/まお (AIVM) の商用許諾は未確認 (設計 §15 の既知 open)。
   → **公開/商用前にライセンス確認を必須ゲート**にする。内部デモ配置は注記の上で許容。

### 部分採用 / 反論
6. **「同一イメージで Runpod へ移設可」は過大 (妥当)** — ネットワーク/シークレット/監視は作り直しが要る。
   → 「コンテナは可搬だが**接続構成は再構築が要る**」と表現を弱める (上記 Cons に反映)。
7. **代替案「Pipecat Cloud worker + 安価 VPS の engine を WAN 越し」(再評価)** — レッドチーム推奨。
   固定費・最小コード・課金暴走が engine 側で起きない利点は**妥当**。ただし §11 の WAN 却下は「自前回線の可用性」が主因で、**managed VPS なら一部緩和**する点も認める。
   反論: それでも (a) worker 側の従量課金は `LIVE_MAX_S` で別途ガード済み、(b) デュオの「同居・低レイテンシ」と AIC-14 完遂を優先する本決定とトレードオフ。**コスト最優先なら VPS 案が優位**であり、運用判断として残す (ユーザー選択は同居 Railway)。

### 保留 (Medium 以下)
- Daily 瞬断時の再接続堅牢性 (`on_client_disconnected` は実装済 `bot.py:579,736`、worst case は `LIVE_MAX_S` で有界)。
- ロールバックの再デプロイ数分ダウン (`TTS_ENGINE` 切替。許容)。
- Railway ログのメトリクス化 (構造化ログ + 集計は別途)。
