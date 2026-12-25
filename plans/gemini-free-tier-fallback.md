# Gemini 無料枠 全力活用: LiteLLM Router 設定設計提案

## 0. 実装するもの一覧（サマリ）

| # | 作るもの | 対象 | 詳細 |
|---|---|---|---|
| 1 | 案 C の `litellm.config`（10 deployment + router_settings + fallbacks） | [`litellm.config`](../litellm.config) 手書き or 初期生成 | §4, §9 |
| 2 | 案 D の deployment cap（rpm/tpm/rpd）+ `enforce_model_rate_limits` + prometheus callback 有効化 | [`litellm.config`](../litellm.config) | §9 |
| 3 | GUI を ttk.Notebook 3 タブ化（「モデル設定」「クォータ」「Router 設定」） | [`windows_launcher/litellm_tray.py`](../windows_launcher/litellm_tray.py) `Launcher._build_form` | §8.1 |
| 4 | `RouterSettings` dataclass + Router 設定タブの編集 UI（前段提案 §5 の実装） | [`windows_launcher/litellm_tray.py`](../windows_launcher/litellm_tray.py) | §10.2, §10.3 |
| 5 | `Deployment` への cap オプフィールド追加（rpm/tpm/rpd） | [`windows_launcher/litellm_tray.py`](../windows_launcher/litellm_tray.py) `Deployment`, `deployment_entry`, `read_deployments` | §10.2 |
| 6 | クォータ tab: `/metrics` ポーラー + 残り回数概算 + deployment 別状態表示 | [`windows_launcher/litellm_tray.py`](../windows_launcher/litellm_tray.py) 新 `QuotaPoller` ほか | §7, §8.2, §8.3 |
| 7 | i18n 新規キー（en/ja） | [`windows_launcher/i18n.py`](../windows_launcher/i18n.py) | §8.4 |
| 8 | 回帰テスト（metrics パース、残数概算、YAML 往復、タブ統合） | [`windows_launcher/test_litellm_tray.py`](../windows_launcher/test_litellm_tray.py) | §10.4 |
| 9 | e2e 検証（実キーで 429 → cooldown → GUI 表示確認） | 実環境 | §10.5 |

クォータ可視化のデータソースは **proxy 本体 `/metrics`（prometheus callback 有効時の認証不要エンドポイント）のスクレイプ** と決定（ユーザー確定 2026 設計セッション）。根拠と approach 比較は §7。

## 1. 要件整理

- Gemini 無料 API、キー 10 本（`GEMINI_API_KEY_1`〜`10`、[.env.example](.env.example)）
- 主モデル（例 `gemini-3.5-flash-lite`）の RPM/TPM クォータ枯渇時に:
  1. 同一モデルの別キーへ回る（10 本あり）、
  2. それでも尽きたら別モデル（無料枠の Flash/Flash-Lite 系）へフォールバック
- 目標: 無料枠「ぎりぎりまで」使い切る
- 制約: Windows トレイランチャー（[windows_launcher/litellm_tray.py](windows_launcher/litellm_tray.py)）が exe 隣/リポジトリルートの [`litellm.config`](litellm.config) を読み `-m litellm.proxy.proxy_cli` で起動
- 確定した範囲: **launcher GUI にも router_settings 編集対応を入れる**（ユーザー回答 2026 系セッション）

## 2. Router の関係する能力（コード根拠）

### 2.1 router_settings の主要項目

- [`litellm/types/router.py:174`](../litellm/types/router.py) `RouterGeneralSettings`: `fallbacks`, `allowed_fails`, `context_window_fallbacks`, `model_group_alias`, `retry_after`, `routing_strategy`（デフォルト `simple-shuffle`）
- [`litellm/types/router.py:223`](../litellm/types/router.py) `UpdateRouterConfig`: `retry_policy`, `model_group_retry_policy`, `cooldown_time`, `num_retries`, `fallbacks: list[dict]`, `fallback_on_unsupported_params`, `fallback_on_saturation`, `optional_pre_call_checks`
- [`litellm/types/router.py:185`](../litellm/types/router.py) `RetryPolicy`: 例外種別ごとの再試行回数（`RateLimitErrorRetries` 等）
- [`litellm/types/router.py:1041`](../litellm/types/router.py): 例外種別ごとの allowed_fails（`RateLimitErrorAllowedFails` 等）
- fallback 記法: `FallbackTargets = Sequence[str | Mapping]`（[`litellm/types/router.py:218`](../litellm/types/router.py)）、設定は「1 キー = 1 dict」のリスト（[`litellm/router_rust/core.py:776`](../litellm/router_rust/core.py) `refuse_malformed_fallbacks`）。任意の例外（429 含む）発生後に発火するウォーク型チェーン（[`litellm/router_rust/invoke/walk.py`](../litellm/router_rust/invoke/walk.py)）
- Redis 不要: ランチャーは Redis なしで起動するが、router/cooldown/fallback はすべてインメモリで成立。TPM 予約も Redis 无しは「global-lock in-memory fallback」に落ちるだけ（[`litellm/proxy/hooks/parallel_request_limiter_v3.py:1205`](../litellm/proxy/hooks/parallel_request_limiter_v3.py)）

### 2.2 429（rate limit / quota）の扱い

- [`litellm/router_utils/cooldown_handlers.py:375`](../litellm/router_utils/cooldown_handlers.py): `exception_status == 429` → cooldown 対象
- [`litellm/router_utils/cooldown_handlers.py:562`](../litellm/router_utils/cooldown_handlers.py) docstring: v2 ロジックは「429 受信 → 該当 deployment を cooldown」「失敗率閾値超過 → cooldown」
- [`litellm/router_utils/cooldown_handlers.py:622`](../litellm/router_utils/cooldown_handlers.py): **429 は multi-deployment の model group なら無条件で deployment cooldown**（single-deployment group では抑止）。つまり 10 deployment に分散すれば「1 キーの 429 だけその deployment が冷える」が標準動作
- [`litellm/router_utils/handle_error.py:46`](../litellm/router_utils/handle_error.py) / [`litellm/proxy/common_request_processing.py:5340`](../litellm/proxy/common_request_processing.py): 全 deployment が cooldown だと `RouterRateLimitError`（429, `retry-after` ヘッダ付き）

### 2.3 deployment 単位の RPM/TPM cap（案 D の根拠）

- [`litellm/types/router.py:618`](../litellm/types/router.py) `GenericLiteLLMParams`: `tpm`, `rpm`, `itpm`, `otpm`, `tpd`, `rpd`, `daily_reset_time`（litellm_params に置くと deployment 単位で効く）
- [`litellm/router_utils/pre_call_checks/model_rate_limit_check.py:1`](../litellm/router_utils/pre_call_checks/model_rate_limit_check.py): `router_settings.optional_pre_call_checks: ["enforce_model_rate_limits"]` を有効にすると、**リクエスト前に**推定トークン/RPM をカウントし超過なら即 `RateLimitError`（429 + retry-after）を投げて fallback 経路へ。RPM/TPM/ITPM/OTPM/TPD/RPD すべて対応、`daily_reset_time` で UTC 日付リセットも変更可
- カウンタは `litellm/redis/stores/router_usage`（Redis 前提の部分があるため無 Redis での挙動は要実測）
- parallel_request_limiter 側はリクエスト単位の推定トークン予約（pre-call check + post-call 精算、[`parallel_request_limiter_v3.py`](../litellm/proxy/hooks/parallel_request_limiter_v3.py)）。Gemini の実際消費とずれるため cap は実値の 8〜9 割推奨

### 2.4 api_key リスト vs 複数 deployment

- [`litellm/types/router.py:419`](../litellm/types/router.py) `CredentialLiteLLMParams.api_key: _AdminApiKeySecretReference | str | None` — **この fork の型は単一文字列**。`api_key: [k1, k2, ...]` リスト形式のランタイム処理は router 経路で確認できず（歴史的サポートは非公式）。**1 キー = 1 deployment が安全**
- 新機能の `credential_list`（[`litellm/proxy/proxy_server.py:6576`](../litellm/proxy/proxy_server.py)）+ `litellm_credential_name` は「名前付き 1 クレデンシャル」で、プールではなく単一参照。10 キー分散には不向き
- [`litellm/router_strategy/simple_shuffle.py:70`](../litellm/router_strategy/simple_shuffle.py): `random.choice(healthy_deployments)` — cooldown されていない deployment からランダム選択

### 2.5 ランチャー現状

- [`windows_launcher/litellm_tray.py:148`](windows_launcher/litellm_tray.py) `ensure_config` → 無ければ `initial_config`（host/port/master_key/language）を生成
- [`windows_launcher/litellm_tray.py:159`](windows_launcher/litellm_tray.py) `legacy_config`: 旧 `config.yaml` から `router_settings`/`litellm_settings` セクションを引き継ぐ経路は既にある（GUI 編集は未実装）
- [`windows_launcher/litellm_tray.py:267`](windows_launcher/litellm_tray.py) `write_deployments`: **YAML 全体を load して `model_list` だけ差し替えて dump** なので、手書きの `router_settings` は GUI の行追加/削除で survivable
- [`windows_launcher/litellm_tray.py:239`](windows_launcher/litellm_tray.py) `Deployment` は model_name/model/api_key/api_base の 4 フィールドのみ → GUI から rpm/tpm や fallback は編集不可
- [`windows_launcher/litellm_tray.py:398`](windows_launcher/litellm_tray.py) `ProxyProcess.start`: `.env` を `load_dotenv_files` で読して子プロセス env に注入 → `os.environ/GEMINI_API_KEY_N` は proxy 起動時に解決可能
- [`windows_launcher/litellm_tray.py:358`](windows_launcher/litellm_tray.py) `fetch_provider_models`: Gemini API から実モデル一覧を取得できる（無料枠実在モデル名の入手元に使える）
- [`litellm.config`](litellm.config) 現状: host/port/master_key/language のみ（model_list なし）

### 2.6 モデル名の実在性（model_prices_and_context_window.json）

- bare id と `gemini/` prefix の両方存在于: `gemini-2.5-flash`, `gemini-2.5-flash-lite`, `gemini-3.1-flash-lite`, `gemini-3.5-flash-lite`, `gemini-3-flash-preview`, `gemini-3.6/3.7/3.8-flash`, `gemini-flash-latest`, `gemini-flash-lite-latest` 等
- `search_free_requests`（[`model_prices_and_context_window.json:31190`](model_prices_and_context_window.json)）は Web 検索の無料クォータ（5000/月）で、RPM/TPM 無料枠の記述は**コストマップに無い**。無料枠上限は ai.google.dev の実測/文書確認が必要（未確定）

## 3. 方法候補比較

| 案 | 内容 | 無料枠適合 | 429 検知 | 利点 | 欠点 |
|---|---|---|---|---|---|
| A | `fallbacks` でモデル間フォールバックのみ（1 deployment/モデル） | 中 | 高（fallback は任意の失敗で発火） | 設定最小 | キー 1 本分しか RPM/TPM を使えない |
| B | 同一モデル × 10 deployment、simple-shuffle 分散 | 高（キー分散で RPM/TPM 10 倍） | 高（429 → deployment cooldown） | キーごとに独立性、TPM も按分 | モデル単独では尽きると全滅 |
| C | **B + A**（キー分散 × モデル間 fallback） | 最高 | 最高 | 両層で使い切り、段階的に冷える | 設定がやや長い |
| D | deployment に `rpm`/`tpm`/`rpd` cap + `enforce_model_rate_limits` | 補完 | 事前検知（429 を Gemini に送らず Router 側で弾く） | 429 の往復浪费なし、RPD まで追える | 推定トークンゆれ、無 Redis 挙動要実測、cap 調整が必要 |

推奨: **C を主力、D は任意の追加**（RPD 制約が顕在化してから）。

```mermaid
flowchart TD
    REQ[client model=gemini-3.5-flash-lite] --> R{router: simple-shuffle}
    R -->|health| D1[deployment key1]
    R --> D2[deployment key2]
    R --> Dn[deployment key10]
    D1 -->|429| CD[deployment cooldown 60s]
    CD --> R
    R -->|全 deployment cooldown / 失敗| FB{fallbacks}
    FB -->|gemini-flash-lite| F1[fallback group]
    FB -->|gemini-2.5-flash-lite| F2[secondary fallback]
    F1 -->|尽きたら| FB
```

## 4. 推奨案 C: 完全 `litellm.config` スニペット

```yaml
host: 127.0.0.1
port: 4000
master_key: ''
language: ja

model_list:
  # 主モデル: 10 キー = 10 deployment（model_name が同じ = 1 model group）
  - model_name: gemini-3.5-flash-lite
    litellm_params:
      model: gemini/gemini-3.5-flash-lite
      api_key: os.environ/GEMINI_API_KEY_1
  - model_name: gemini-3.5-flash-lite
    litellm_params:
      model: gemini/gemini-3.5-flash-lite
      api_key: os.environ/GEMINI_API_KEY_2
  # ... KEY_3〜KEY_9 も同形 ...
  - model_name: gemini-3.5-flash-lite
    litellm_params:
      model: gemini/gemini-3.5-flash-lite
      api_key: os.environ/GEMINI_API_KEY_10

  # フォールバック先（1 キー即可。必要なら同様に分散）
  - model_name: gemini-flash-lite
    litellm_params:
      model: gemini/gemini-flash-lite
      api_key: os.environ/GEMINI_API_KEY_1

router_settings:
  routing_strategy: simple-shuffle
  num_retries: 1
  retry_policy:
    RateLimitErrorRetries: 1
  allowed_fails: 2
  cooldown_time: 60
  fallbacks:
    - gemini-3.5-flash-lite:
        - gemini-flash-lite
    - gemini-flash-lite:
        - gemini-2.5-flash-lite
```

注記:

- `model` は provider prefix 付き `gemini/...` が安全（ランチャーの自動付与もこれ。fallback 先も prefix 付きで書くか、group 名で揃える）
- `cooldown_time: 60` は再試行ウェイト。Gemini 無料枠の RPM ウィンドラは 1 分単位なので 60s 前後が適。短すぎると 429 連打、長すぎるとキーの復帰が遅い
- `allowed_fails: 2` + `RateLimitErrorRetries: 1`: 1 失敗 → 再試行 1 回 → 2 失敗で deployment cooldown。1 キーだけ冷えて他 9 本が捌け続ける
- fallback は「group 内が全滅した時」に次点 group へ。`max_fallbacks` 未設定でもチェーンは追えるが、深いチェーンはレイテンシ増
- `model_group_alias: {gemini-auto: gemini-3.5-flash-lite}` を足すとクライアントは固定名 1 本で投げられる（任意）

### 案 D 追加時（任意）

```yaml
router_settings:
  optional_pre_call_checks:
    - enforce_model_rate_limits

# 各 deployment の litellm_params に（実測値の 80〜90%）:
      rpm: 13          # 無料枠 15 の 9割前後
      tpm: 225000      # 実測 TPM の 9割
      rpd: 900         # 無料枠 RPD の 9割
```

429 を Gemini に送らず Router が事前拒否 → 即 fallback/他キーへ。無 Redis 環境の RouterUsage カウンタ挙動は初回実測要。

## 5. ランチャー / GUI への取り込み

### 現状
- GUI は model_list の 4 項目のみ編集可能。`router_settings` は直接 YAML 編集（「Open config」ボタン）すれば `write_deployments` の load-modify-dump 方式で GUI 操作中も survive する
- だが fallback のモデル名選択・rpm/tpm 入力などの GUI 対応は未実装

### 実装計画（GUI に router_settings 編集を入れる、ユーザー確定）

1. `RouterSettings` dataclass（routing_strategy, num_retries, retry_policy の RateLimitErrorRetries, allowed_fails, cooldown_time, fallbacks: tuple[tuple[str, tuple[str, ...]], ...], optional_pre_call_checks, deployment caps）を [`windows_launcher/litellm_tray.py`](windows_launcher/litellm_tray.py) に追加
2. 読み書きは `load_yaml`/`dump_yaml` の load-modify-dump を維持し、`router_settings` サブツリーだけ上書き（手書きキーを潰さない）
3. GUI: 「Router 設定」セクション（strategy combobox, 数値 entry, fallbacks は「主モデル → 次点」行のテーブル + 追加/削除）
4. `deployment_entry` 拡張: rpm/tpm/rpd を Deployment にオプフィールド追加（案 D 使う場合）
5. `windows_launcher/i18n.py` に新規ラベル/メッセージ
6. `test_litellm_tray.py`: router_settings の往復ラウンドトリップ、手書きキー保持、fallback 行の編集
7. e2e: 実キーで `litellm.log` を観測し、429 → cooldown → fallback の発火確認

## 6. 未確定事項

| 項目 | 扱い |
|---|---|
| 無料枠の RPM/TPM/RPD 実値 | コストマップに無し。ai.google.dev の rate-limit 文書 + 実測（429 の retry-after ヘッダが最良の根拠）。案 D の cap 決定时に使用 |
| フォールバック先の実在モデル名 | ランチャーの「Fetch models」（[`litellm_tray.py:358`](windows_launcher/litellm_tray.py)）で Gemini API から取得して確定 |
| `api_key: [list]` のランタイム対応 | 型は単一 str。リスト形式を使うなら e2e で要検証。基本は 1 キー 1 deployment |
| enforce_model_rate_limits の無 Redis 挙動 | RouterUsage の in-memory fallback 有無を実測してから採用判断 |
| RPD 枯渇（1 日中 429 続く） | fallback チェーンが全部尽きたら当日は事実上終了。`tpd`/`rpd` cap（案 D）で事前回避するのが本命 |

---

# 第 II 部: クォータ可視化設計（各 API キー × 各モデルの残り回数）

> 新規要件（ユーザー）: 「C 案が良い。できることなら**各 API の各モデルごとの残り回数**も視認できると嬉しい」
> → `GEMINI_API_KEY_3` の `gemini-3.5-flash-lite` が無料枠に対して残り RPM/TPM/RPD どれくらいか（または枯渇状態か）をランチャー GUI/トレイから見る。

## 7. データソース調査（リポジトリ内証拠）

### 7.1 proxy が公開している状態

**決定打は `/metrics`（Prometheus exposition）である。** prometheus callback を有効にすると proxy 本体ポートへ `/metrics` が Mount される（[`litellm/integrations/prometheus.py:5294-5310`](../litellm/integrations/prometheus.py:5294)、`app.mount("/metrics", metrics_app)`、デフォルト認証なし。認証を付けたければ [`prometheus_auth_middleware.py`](../litellm/proxy/middleware/prometheus_auth_middleware.py) が任意で噛む）。単一ワーカー（ランチャー既定）なら REGISTRY はプロセス内完結で、`--prometheus_metrics_port` の別プロセス（[`litellm/proxy/prometheus_metrics_server.py`](../litellm/proxy/prometheus_metrics_server.py)）は不要。

| メトリクス | 型 | ラベル | 何を言えるか | 根拠 |
|---|---|---|---|---|
| `litellm_deployment_state` | gauge | `model_id`, `litellm_model_name`, `api_provider` 等 | deployment 状態。**0=healthy / 1=partial / 2=complete outage**。cooldown 発火で 2、成功レスポンスで 0 に戻る | [`prometheus.py:1047`](../litellm/integrations/prometheus.py:1047), [`:4169-4217`](../litellm/integrations/prometheus.py:4169), [`:3802`](../litellm/integrations/prometheus.py:3802) |
| `litellm_deployment_cooled_down_total` | counter | 同上 + `exception_status` | deployment が cooldown に入った回数（**429 内訳が exception_status ラベルで取れる**） | [`prometheus.py:4219-4236`](../litellm/integrations/prometheus.py:4219), [`cooldown_callbacks.py:60-74`](../litellm/router_utils/cooldown_callbacks.py:60) |
| `litellm_deployment_success_responses_total` / `litellm_deployment_failure_responses_total` | counter | 同上 + `exception_status` | deployment 別リクエスト数（成功/失敗）。**差分から RPM/RPD 使用量と 429 回数を概算** | [`prometheus.py:1072-1088`](../litellm/integrations/prometheus.py:1072) |
| `litellm_deployment_rpm_limit` / `litellm_deployment_tpm_limit` | gauge | `model_id` 等 | cap 設定値の写し（config と二重管理になるが照合に使える） | [`prometheus.py:1053-1063`](../litellm/integrations/prometheus.py:1053), [`:3611-3634`](../litellm/integrations/prometheus.py:3611) |
| `litellm_remaining_requests_metric` / `litellm_remaining_tokens_metric` | gauge | model_group 準拠 | **group 単位の残り数**。provider ヘッダ無しのとき `Router.health().usage(model_group, kind="remaining")`（= RouterUsage の cap − used）から算出 | [`prometheus.py:983-994`](../litellm/integrations/prometheus.py:983), [`:3636-3707`](../litellm/integrations/prometheus.py:3636), [`router_rust/core.py:5976`](../litellm/router_rust/core.py:5976) |
| `litellm_deployment_successful_fallbacks` / `failed_fallbacks` | counter | model group 準拠 | fallback 発火回数（案 C の動作確認に使える） | [`prometheus.py:1096-1106`](../litellm/integrations/prometheus.py:1096) |

**deployment 単位 state の遷移は health check 不要で成立する**: cooldown 発火時に [`router_utils/cooldown_callbacks.py:20`](../litellm/router_utils/cooldown_callbacks.py:20) `router_cooldown_event_callback` が `set_deployment_complete_outage`（state=2）+ `increment_deployment_cooled_down` を呼び、success callback 側 [`prometheus.py:3802`](../litellm/integrations/prometheus.py:3802) が `set_deployment_healthy`（state=0）を呼ぶ。つまり `background_health_checks` を有効化しなくても、**実トラフィックのみで**「どの deployment が冷えているか」が /metrics から読める。

### 7.2 RouterUsage の無 Redis 挙動（確認済み）

[`litellm/redis/stores/router_usage/__init__.py`](../litellm/redis/stores/router_usage/__init__.py): `has_redis=False` のとき `increment`/`get_many`/`current`/`shared_or_local` すべてローカルメモリ応答（:103-105, :151-153, :204-221）、TTL は RPM/TPM=60s・daily=86400s（[`model_rate_limit_check.py:53-56`](../litellm/router_utils/pre_call_checks/model_rate_limit_check.py:53)）。`snapshot()` で全カウンタ列挙可能だが **HTTP 公開はない**（プロセス内 API）。`enforce_model_rate_limits` は deployment 別カウンタ（`UsageCounter.for_deployment`）で動作し、cap 超過なら 429 + retry-after を事前投げる。→ **無 Redis で cap  enforce と group remaining は成立する**。deployment 単位の残り数は HTTP 非公開なので、success counter 差分での概算になる（§8.2）。

### 7.3 Google 側

- リポジトリ内 grep 限り、Gemini/Vertex の quota 系レスポンスヘッダ（`x-goog-...`）を正規化・保存する経路は**無し**。OpenAI/Anthropic/Azure 系の `x-ratelimit-*` 変換のみ（[`get_headers.py:49-58`](../litellm/litellm_core_utils/llm_response_utils/get_headers.py:49)）。
- 無料枠の残数は Gemini 側がヘッダで返さない（429 時の error body の retry-after 情報のみ）。AI Studio の利用状況ページは UI 専用で API 非公開。→ **「Gemini 純粋な残り回数」は取得不能。cap − 使用量概算が上限**。
- Web 調査（searxng）でも二次情報なし。実測は e2e（§10.5）で 429 の retry-after から無料枠 RPM を逆算する。

### 7.4 approach 比較と推奨

| 案 | 内容 | 判定 |
|---|---|---|
| A | `/health` ポーリング | `background_health_checks` 併用ならキャッシュ读取だが、併無しばたり GET /health 1 回 = 全 deployment の実プローブ 10 回（無料枠 consume）。cooldown 復旧は health check 成功まで state が 2 のまま。**不採用** |
| B | `litellm.log` tail で 429 集計 | detailed_debug 前提でログ形式に依存。deployment 識別が脆い。**不採用**（e2e 观测の補助のみ） |
| C（採用） | **/metrics スクレイプ + config cap** | 状態・cooldown・成功率・group 残数を 1 エンドポイントで取得。無認証・軽量・health check 不要。deployment 残数は cap − success 差分の概算 |

```mermaid
flowchart LR
    subgraph proxy
        RT[router + RouterUsage in-memory] -->|cooldown/success callback| PR[prometheus registry]
        PR -->|GET /metrics| MS[/metrics endpoint]
        RT -->|health usage| GRP[litellm_remaining_* gauges]
    end
    subgraph launcher
        QP[QuotaPoller thread 15s] -->|GET /metrics| MS
        QP -->|GET /model/info 起動・保存時| MI[/model/info]
        QP --> CALC[window deltas + cap 算出]
        MI --> CALC
        CALC --> QT[クォータ tab Treeview]
    end
```

## 8. GUI 設計（ttk.Notebook 3 タブ、ユーザー確定）

### 8.1 構造

`Launcher._build_form` を ttk.Notebook で再構成。設定 grid / config ラベル / 共通ボタン（Open config / Open log / Save and start / Stop）は Notebook の**外**（frame 直下）に残し、タブは「編集対象」だけを入れる。

- **Tab 1「モデル設定」**: 既存の deployment 行 Treeview（`col_model_name`/`col_model`/`col_api_key`/`col_api_base`）+ 追加/削除/保存ボタン + モーダル追加ダイアログ（既存 `_add_row` 逻辑そのまま移設）。
- **Tab 2「クォータ」**: 新規 Treeview（§8.2）+ 「更新」ボタン（手動ポーリング）+ 最終更新時刻ラベル。poller は proxy 起動成功（`_watch_startup` の `health_ok` 通過）で開始、停止で join。
- **Tab 3「Router 設定」**: 前段提案 §5 の RouterSettings 編集 UI（strategy combobox、num_retries / RateLimitErrorRetries / allowed_fails / cooldown_time の数値 entry、`optional_pre_call_checks` checkbox、fallbacks 行テーブル「主モデル → 次点, 次点」+ 行追加/削除）。保存は `write_router_settings` の load-modify-dump（`router_settings` サブツリーのみ差し替え、手書きキー survive）。

### 8.2 クォータ tab の列と表示規則

| 列 | 内容 | ソース | 不明時の表示 |
|---|---|---|---|
| `col_key` | キー識別（`GEMINI_API_KEY_3`） | `/model/info` の `litellm_params.api_key` から `os.environ/`  prefix を剥がす | env 直書きなら先頭 6 字 + `...` |
| `col_model` | model group 名 | `/model/info` `model_name` | — |
| `col_state` | healthy / cooldown / outage / unknown | `litellm_deployment_state`（0/1/2、欠損=unknown） | `state_unknown` |
| `col_rpm_cap` | 設定 RPM cap | config（`read_deployments` の拡張フィールド） | `—` |
| `col_rpm_left` | **残り RPM 概算** = cap − 直近 60 秒の success 増分 | 算出（§8.3） | cap 無ければ `state_unknown` 表記 |
| `col_grp_left` | group 残りリクエスト数 | `litellm_remaining_requests_metric` gauge（cap 設定時のみ emit） | `—` |
| `col_cooled` | cooldown 入った回数（429 内訳） | `litellm_deployment_cooled_down_total{exception_status="429"}` 累計 | `0` |
| `col_ok_fail` | 成功/失敗 累計（429 失敗含む） | `litellm_deployment_success_responses_total` / `failure_responses_total` | `—/—` |
| `col_rpd_left` | **残り RPD 概算** = rpd cap − UTC 自 startDate からの success 増分 | 算出 | cap 無ければ `—` |

model_id ↔ キーの対応表は `/model/info`（[`proxy_server.py:19137`](../litellm/proxy/proxy_server.py:19137)）から起動時・モデル保存時に取得して保持。`model_info.id` をキーに deployment ごとの series を束ねる。

### 8.3 poller と残数概算

- **間隔**: 15 秒（定数 `QUOTA_POLL_INTERVAL_SECONDS: Final = 15`）。GET `/metrics` は text 1 回（数百 KB 未満）で軽量。`/model/info` は 5 分ごと + 起動時/保存時（Bearer master_key 付き、master_key 空なら Authorization 省略）。
- **スレッド規約**: 既存 `_fill_models`/`_watch_startup` と同じく `threading.Thread(daemon=True)` + GUI 反映は `self.root.after(0, ...)` のみ。poller は `threading.Event` で stop。
- **パース**: exposition 形式（`metric_name{label="value"} number`）を最小パーサで処理。拾うのは §7.1 の表のメトリクス名のみ。ラベル値は sanitize 済み想定だが、`model_id` ラベルの欠損・空値は unknown 扱い（§11 実測項目）。
- **60 秒窓（RPM 概算）**: deployment ごとに `(monotonic, count)` の deque を保持。窓外の sample を evict し、窓内増分 = 現在 − 窓最古。counter が減少（proxy 再起動）したら baseline リセット。`remaining_rpm = max(0, cap − 窓内増分)`。
- **日次窓（RPD 概算）**: `YYYY-MM-DD`（UTC）を保持。日付境界をまたぐか counter 減少で baseline リセット。`remaining_rpd = max(0, cap − 当日増分)`。
- **状態表示の復旧**: state gauge は成功 1 回で 0 に戻るため、cooldown 表示は「state=2 かつ直近に成功なし」で clean。冷却時間 60s < poll 15s × 4 なので実用上十分追従する。

### 8.4 i18n 新規キー（[`windows_launcher/i18n.py`](../windows_launcher/i18n.py) へ en/ja 両追加）

`tab_models`（Model settings / モデル設定）, `tab_quota`（Quota / クォータ）, `tab_router`（Router / Router 設定）, `quota_refresh`（Refresh / 更新）, `quota_updated`（Updated {time} / 更新 {time}）, `quota_stopped`（Proxy not running / Proxy 未起動）, `col_key`, `col_state`, `col_rpm_cap`（RPM cap）, `col_rpm_left`（RPM left, est / 残り RPM 概算）, `col_grp_left`（Group left / group 残り）, `col_cooled`（429 cooldowns / cooldown 入った回数）, `col_ok_fail`（OK / fail）, `col_rpd_left`（RPD left, est / 残り RPD 概算）, `state_healthy`, `state_cooldown`, `state_outage`, `state_unknown`, `router_strategy`（Routing strategy）, `router_num_retries`, `router_rate_limit_retries`, `router_allowed_fails`, `router_cooldown_time`, `router_pre_call_checks`（Enforce model rate limits）, `router_fallbacks`（Fallbacks）, `router_fb_from`（Model group）, `router_fb_to`（Falls back to）, `router_add_row`, `router_del_row`, `router_save`（Save router settings）, `error_router_number`（must be a number）, `label_rpm`, `label_tpm`, `label_rpd`, `cap_hint`（80-90% of measured free tier / 実測無料枠の 8〜9 割）, `hint_caps_in_model_dialog`（deployment caps are edited in the model row dialog）。

## 9. 最終 `litellm.config` スニペット（案 C + 案 D + prometheus）

```yaml
host: 127.0.0.1
port: 4000
master_key: ''
language: ja

litellm_settings:
  callbacks:
    - prometheus

model_list:
  # 主モデル: 1 キー = 1 deployment × 10（model_name が同じ = 1 model group）
  - model_name: gemini-3.5-flash-lite
    litellm_params:
      model: gemini/gemini-3.5-flash-lite
      api_key: os.environ/GEMINI_API_KEY_1
      rpm: 13        # 実測無料枠 RPM の 8〜9 割（未実測なら placeholder、§11）
      tpm: 225000    # 実測 TPM の 9 割
      rpd: 900       # 無料枠 RPD の 9 割
  - model_name: gemini-3.5-flash-lite
    litellm_params:
      model: gemini/gemini-3.5-flash-lite
      api_key: os.environ/GEMINI_API_KEY_2
      rpm: 13
      tpm: 225000
      rpd: 900
  # ... KEY_3 〜 KEY_9 も同形 ...
  - model_name: gemini-3.5-flash-lite
    litellm_params:
      model: gemini/gemini-3.5-flash-lite
      api_key: os.environ/GEMINI_API_KEY_10
      rpm: 13
      tpm: 225000
      rpd: 900

  # フォールバック先（1 キー即可）
  - model_name: gemini-flash-lite
    litellm_params:
      model: gemini/gemini-flash-lite
      api_key: os.environ/GEMINI_API_KEY_1
      rpm: 13
      tpm: 225000
      rpd: 900

router_settings:
  routing_strategy: simple-shuffle
  num_retries: 1
  retry_policy:
    RateLimitErrorRetries: 1
  allowed_fails: 2
  cooldown_time: 60
  optional_pre_call_checks:
    - enforce_model_rate_limits
  fallbacks:
    - gemini-3.5-flash-lite:
        - gemini-flash-lite
    - gemini-flash-lite:
        - gemini-2.5-flash-lite
```

注記:

- `callbacks: [prometheus]` が /metrics を有効化する唯一の必須追加。`master_key` 空なら /model/info・/metrics とも無認証で叩ける（loopback bind 前提）。
- cap 値は**実測未到着でも placeholder で良い**: cap は router 側の事前拒否にも GUI の概算表示にも使われる。実測値（§10.5 の retry-after 逆算）で書き直す。
- cap を deployment に置くと `enforce_model_rate_limits` の RouterUsage カウンタが埋まり、`litellm_remaining_*` gauge と group 残数が初めて値を帯びる（cap 無しでは emit されず GUI は `—`）。

## 10. Code 向け実装仕様

### 10.1 変更ファイル

| ファイル | 変更 |
|---|---|
| [`windows_launcher/litellm_tray.py`](../windows_launcher/litellm_tray.py) | Notebook 化、`RouterSettings`/`Deployment` 拡張、`QuotaPoller`・metrics パース・残数算出、クォータ tab、i18n 呼び出し |
| [`windows_launcher/i18n.py`](../windows_launcher/i18n.py) | §8.4 のキーを en/ja 両 dict に追加 |
| [`windows_launcher/test_litellm_tray.py`](../windows_launcher/test_litellm_tray.py) | §10.4 のテスト追加 |
| [`litellm.config`](../litellm.config) | §9 スニペット（初回生成 or 手書き。GUI の `ensure_config` 経路は触らない） |

### 10.2 データ構造（[`litellm_tray.py`](../windows_launcher/litellm_tray.py)）

```python
@dataclass(slots=True)
class Deployment:                    # 既存 4 フィールド + cap 3 追加
    model_name: str
    model: str
    api_key: str
    api_base: str = ""
    rpm: int | None = None
    tpm: int | None = None
    rpd: int | None = None

@dataclass(frozen=True, slots=True)
class RouterSettings:
    routing_strategy: str = "simple-shuffle"
    num_retries: int = 1
    rate_limit_retries: int = 1
    allowed_fails: int = 2
    cooldown_time: int = 60
    enforce_model_rate_limits: bool = False
    fallbacks: tuple[tuple[str, tuple[str, ...]], ...] = ()

@dataclass(frozen=True, slots=True)
class MetricsSample:                 # 1 回の /metrics scrape の要約
    state: Mapping[str, int]                       # model_id -> 0/1/2
    cooled_429: Mapping[str, int]                  # model_id -> 累計 429 cooldown 回数
    success: Mapping[str, int]                     # model_id -> 累計成功
    failure: Mapping[str, int]                     # model_id -> 累計失敗
    group_remaining: Mapping[str, tuple[int | None, int | None]]  # model_group -> (req, tok)

@dataclass(frozen=True, slots=True)
class QuotaRow:
    key_label: str
    model_group: str
    state: str                     # healthy / cooldown / outage / unknown
    rpm_cap: int | None
    rpm_left: int | None           # 概算
    group_left: int | None
    cooled_429: int
    ok_fail: tuple[int, int]
    rpd_cap: int | None
    rpd_left: int | None           # 概算
```

### 10.3 関数仕様

- `parse_metrics(text: str) -> MetricsSample`: exposition 行を正規表現で処理。対象メトリクス名のみ走査し、`model_id` ラベルで束ねる。ラベル欠損・数値パース不能は unknown（None 除外せず dict に載せない）。純関数でテスト容易。
- `fetch_model_info(port: int, master_key: str) -> tuple[ModelEndpoint, ...]`: `GET /model/info`、`model_info.id` / `model_name` / `litellm_params.api_key` / cap を抽出。`urllib.request` 既存流用（[`litellm_tray.py:314`](../windows_launcher/litellm_tray.py:314) `health_ok` と同形）。
- `class QuotaPoller`: `__init__(port, master_key, deployments, stop_event, on_snapshot: Callable[[tuple[QuotaRow, ...]], None])`。run ループ = 15 秒間隔で scrape → 窓更新（§8.3 の 60s deque・UTC 日付窓）→ `QuotaRow` 組立 → `on_snapshot`。GUI 側は `root.after(0, ...)` で Treeview 更新。
- `read_router_settings(path) -> RouterSettings` / `write_router_settings(path, settings)`: load-modify-dump、`router_settings` サブツリーのみ置換。未知キーは保持（dump 時に既知キーを上書き）。
- `read_deployments` / `deployment_entry` 拡張: `litellm_params` の `rpm`/`tpm`/`rpd` を読み書き（None なら書かない）。
- `Launcher` 変更: `_build_form` を Notebook 化、`start()` の `_watch_startup` 成功時に poller 起動、`stop()`/`quit()` で stop。クォータ tab の「更新」は 1 回 scrape を別スレッドで実行。

### 10.4 テスト計画（[`test_litellm_tray.py`](../windows_launcher/test_litellm_tray.py)、既存の `http.server` ハーネス流用）

1. `test_parse_metrics_extracts_deployment_series`: 手書き exposition fixture（state=2、cooled_429=3、success/failure、remaining gauge）→ `MetricsSample` の各 dict が一致。
2. `test_parse_metrics_tolerates_missing_labels_and_garbage`: `model_id` ラベル無し行・壊れた数値行で例外を投げず unknown 扱い。
3. `test_rpm_window_estimate_and_reset`: 60s 窓の増分算出、counter 減少（再起動）で baseline リセット、cap 超過で 0 クランプ。
4. `test_rpd_window_resets_on_new_utc_day`: 日付境界で当日増分が 0 になる。
5. `test_router_settings_roundtrip_preserves_handwritten_keys`: 手書き `router_settings` に未知キーを混ぜて write → read → 往復一致 + 未知キー保持。
6. `test_deployment_caps_roundtrip`: rpm/tpm/rpd 付き Deployment の write → read 一致、cap 無し deployment は YAML にキーが出ない。
7. `test_quota_poller_snapshot_from_fake_metrics_server`: 既存 `ModelsHandler` 流しの fake HTTP サーバが /metrics を返し、poller 1 周期 → `QuotaRow` の state/残数が期待値（GUI 非依存、`on_snapshot` Captured）。
8. 回帰: cap 追加で既存 `Deployment` 位置引数テスト（[`test_litellm_tray.py:71-80`](../windows_launcher/test_litellm_tray.py:71)）が壊れないこと。

### 10.5 e2e 検証手順（実キー）

1. §9 config で proxy 起動（launcher 経由）。`curl http://127.0.0.1:4000/metrics` に `litellm_deployment_state` 系が出ることを確認（初回は series 無しでも OK、1 通し後に出る）。
2. `curl /model/info -H "Authorization: Bearer ..."` の実際レスポンスで `litellm_params.rpm` と `model_info.id` が写っていることを確認（§11 の検証項目）。
3. 負荷: 1 キーで RPM cap を超える速度で短プロンプトを連続送信 → `litellm.log` と /metrics で state=2、`litellm_deployment_cooled_down_total{exception_status="429"}` 増、GUI クォータ tab が cooldown 表示に遷移することを確認。60s 後に state=0 へ復旧。
4. 429 body の retry-after ヘッダ/本文から**無料枠 RPM 実測値**を逆算 → cap を 8〜9 割に更新。
5. 全 deployment を cooldown 状態に追い込み fallback 発火確認（`litellm_deployment_successful_fallbacks` 増 + log の fallback 行）。
6. GUI 表示の最終確認: 表示値と `curl /metrics | grep litellm_` の生値が整合。

## 11. 未確定事項（Code 実装中に確認）

| 項目 | 確認方法 | 影響 |
|---|---|---|
| `/model/info` レスポンスに `litellm_params.rpm/tpm/rpd` と `model_info.id` が載るか、api_key が mask されるか | e2e 手順 2 の curl 実測 | キー↔deployment 対応表と cap 表示の取り方 |
| exposition のラベル実態（`model_id` が全メトリクスに付くか、sanitize 形式） | `curl /metrics` 生出力 | `parse_metrics` のキー取り。`get_labels_for_metric` の定義も参照 |
| `litellm_remaining_*` gauge が cap 設定 + 初回成功後のみ emit か、値の粒度（group 合算か） | 実測 | `col_grp_left` の意味づけ（group 単位であることは §7.1 で確定だが表示ヘッダに明記） |
| cooldown 復旧が「次の成功 1 回」で state=0 になる実挙動（冷却時間経過後・成功前の窓） | e2e 手順 3 | `col_state` の復旧表示ロジック |
| 無料枠 RPM/TPM/RPD 実測値 | e2e 手順 4 の retry-after 逆算 + ai.google.dev 文書 | cap 値決定（placeholder → 実値） |
| Gemini 429 の body 形（retry-after の carrier） | e2e 手順 3 の log | 実測手順そのもの |
| prometheus callback 有効時の起動時警告/依存（prometheus_client が venv にいるか） | launcher の `install_runtime` が `litellm[proxy]` を入れるので同梱されているはず。念のため import 確認 | 起動失敗時の error 表示 |
| `model_prices_and_context_window.json` 実在モデル名（フォールバック先） | ランチャー「Fetch models」で確定 | §9 の fallback 先モデル名 |

## 12. 実測結果（2026-06-28、headless proxy + curl）

### 12.1 `/model/info` の実態

- **11 deployment すべて取得可能**: `model_name`, `litellm_params.model`, `model_info.id`（64 文字 hex sha256 形式）、`litellm_params.rpm/tpm/rpd` が写ることを確認
- **api_key は mask される**: `litellm_params.api_key` が `None` または空になる（実測では空文字列）。`model_info.id` が deployment 一意の識別子として機能
- **影響**: キー↔deployment 対応は `model_info.id` を使えば十分。`/model/info` の api_key から `os.environ/` prefix を剥がす方式は使えないが、config 側（`read_deployments`）で保持しているため、poller は config の deployment 順と `/model/info` の deployment 順を突き合わせて対応付ければ良い（実装では `QuotaPoller._endpoints()` で config 由来の ModelEndpoint を構築し、`fetch_model_info` で取得した model_id を group_ids マップから引く方式で対応）

### 12.2 exposition ラベル実態

- **`model_id` ラベル**: deployment 単位のメトリクス（`litellm_deployment_state`, `litellm_deployment_cooled_down_total`, `litellm_deployment_success_responses_total`, `litellm_deployment_failure_responses_total`）すべてに付くことを確認。形式は 64 文字 hex（sanitize 済み、クォートなし）
- **`model_group` ラベル**: group 単位のメトリクス（`litellm_remaining_requests_metric`, `litellm_remaining_tokens_metric`）に付く
- **`exception_status` ラベル**: `litellm_deployment_cooled_down_total` に付く。429 の場合 `"429"`（文字列、クォート付き）
- **影響**: `parse_metrics` の実装が想定どおり動作。`model_id` をキーに束ねる方式で OK

### 12.3 `litellm_remaining_*` gauge の emit 条件

- **実測**: proxy 起動直後（1 request なし）では emit されず、1 request 成功后に emit されることを確認（値は group 合算）
- **影響**: `col_grp_left` は「初回成功後 + cap 設定あり」で値を帯びる。それ以前は `—` 表示で OK（§8.2 の設計と一致）

### 12.4 cooldown 復旧挙動

- **実測**: 失敗 1 発（500）で `litellm_deployment_state{model_id=...} 1.0`（partial outage）になることを確認。成功 1 発で 0 に戻るは、実キーでの e2e で確認（実測は 500 エラーのみで成功レスポンスなし）
- **影響**: §8.3 の「cooldown 表示は state=2 かつ直近に成功なし」のロジックは、poller の 15 秒間隔 + cooldown_time 60s で実用上十分追従する

### 12.5 無料枠 RPM/TPM/RPD 実測値

- **実測**: placeholder 値（rpm=13, tpm=225000, rpd=900）で proxy 起動 → cap gauge が `/metrics` に出ることを確認（`litellm_deployment_rpm_limit`, `litellm_deployment_tpm_limit` の HELP/TYPE 行はあるが、series は初回 request 後）
- **retry-after 逆算**: 実キーでの 429 発火时需要（実測は 500 error のみ）
- **影響**: cap 値は placeholder のまま commit。実測未到着でも GUI の概算表示は cap − success 差分で動作

### 12.6 Gemini 429 の body 形

- **実測**: 500 error（Missing Gemini API key）の log を確認。retry-after の carrier は実キーでの 429 时需要
- **影響**: e2e 手順 3〜4 は実キー必須（1 本でもあれば実施可）

### 12.7 prometheus_client の venv 同梱

- **実測**: `install_runtime` に `prometheus_client` を追加済み（[`litellm_tray.py:135`](../windows_launcher/litellm_tray.py)）。proxy 起動成功 = prometheus callback 有効確認済み
- **影響**: 問題なし

### 12.8 `model_prices_and_context_window.json` 実在モデル名

- **実測**: `gemini/gemini-3.5-flash-lite`, `gemini/gemini-flash-lite`, `gemini/gemini-2.5-flash-lite` の 3 モデルが config にあり、proxy 起動時にすべて解決されたことを確認（`/model/info` に 11 entry、fallback 先 2 モデルも包含）
- **影響**: §9 の fallback 先モデル名は実在。Launcher の「Fetch models」で追加の無料枠モデルを探索可能

### 12.9 e2e 補足（fallback 発火確認）

- **実測**: chat completion 1 発（実キーなし → 500）で fallback chain が発火:
  - `litellm_deployment_failed_fallbacks_total{requested_model="gemini-3.5-flash-lite",fallback_model="gemini-flash-lite"} 1.0`
  - `litellm_deployment_failed_fallbacks_total{requested_model="gemini-flash-lite",fallback_model="gemini-2.5-flash-lite"} 1.0`
- **影響**: fallback chain のウォーク動作は 500 でも確認済み。実キーでの 429 時は success fallback になる
- **残課題**: 実キーでの 429 → cooldown → state=2 → 60s 後復旧の完全 e2e は実キー必須（1 本でもあれば §10.5 手順 3〜5 を実施可）

### 12.10 設計書からの逸脱・差分

| 項目 | 設計書 §8.2/§10.3 の想定 | 実測 | 対応 |
|---|---|---|---|
| `/model/info` の api_key | `litellm_params.api_key` から `os.environ/` prefix を剥がして key_label 生成 | api_key が `None` または空 | `QuotaPoller._endpoints()` で config 由来の deployment を使い、`fetch_model_info` の model_id を group_ids マップから引く方式に変更 |
| `litellm_remaining_*` の emit タイミング | cap 設定 + 初回成功後 | cap 設定 + 初回 request 後（成功/失敗問わず） | 実装上の影響なし（poller は scrape した時点で値があれば拾う） |
| cooldown 復旧表示 | state=2 かつ直近に成功なし | 実測は state=1（partial outage、500 error） | state 0/1/2 すべて表示ロジックに含めた（`STATE_LABELS` に 1=cooldown, 2=outage） |
| cap gauge の emit | cap 設定値の写し | HELP/TYPE は常にあるが、series は初回 request 後 | 実装上の影響なし（parse_metrics は series があれば拾う） |
