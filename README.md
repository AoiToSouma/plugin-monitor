# XDC Plugin Node Monitor

Grafana + Prometheus による XDC Plugin Node 監視スタック。

## 構成

```
Plugin Node x4 (:6689/metrics)
        ↓ pull (30秒ごと)
  Prometheus (:9090)   ← メトリクス収集・保存・クエリ
        ↓
    Grafana (:8090)    ← ダッシュボード表示
        ↓
  nginx (80/443)       ← リバースプロキシ (HTTPS)
        ↓
     ブラウザ
```

### Prometheus

メトリクスの収集・保存・クエリを担当。ブラウザから `http://localhost:9090` でExplorer（管理画面）にアクセスでき、PromQLでメトリクスを直接クエリできる。外部には公開せず、SSHトンネル経由でアクセスする。

### Grafana

Prometheusのデータを可視化するダッシュボード。nginxのリバースプロキシ経由で `https://your.domain.example` からアクセスする。

## SSHトンネルでのアクセス

PrometheusのExplorerは外部に公開しないため、SSHトンネルでローカルPCから安全にアクセスする。

```bash
# ローカルPCで実行
ssh -L 9090:localhost:9090 ユーザー名@監視VPSのIP
```

接続後、ローカルのブラウザで `http://localhost:9090` を開く。

> GrafanaはSSHトンネルでもアクセス可能。nginxのセットアップ前の動作確認や、外部に公開せず使いたい場合は以下を使う：
>
> ```bash
> ssh -L 8090:localhost:8090 ユーザー名@監視VPSのIP
> ```
>
> 接続後、ローカルのブラウザで `http://localhost:8090` を開く。

## 監視対象ノード

監視対象のIPアドレスは `prometheus/prometheus.yml` に直接記載してください（テンプレート: `prometheus/prometheus.yml.example`）。

## セットアップ

### 1. Dockerのインストール（未インストールの場合）

```bash
curl -fsSL https://get.docker.com | sh
```

インストール後、現在のユーザーをdockerグループに追加する。これをしないと `docker` コマンド実行時に `permission denied` エラーが発生する。

```bash
sudo usermod -aG docker $USER
newgrp docker
```

> `newgrp docker` が効かない場合は一度ログアウト→ログインし直す。

### 2. Prometheusの設定

```bash
cp prometheus/prometheus.yml.example prometheus/prometheus.yml
```

`prometheus/prometheus.yml` を編集して各ノードのIPアドレスを記載する。

### 3. Grafanaパスワードの変更

`docker-compose.yml` の以下の行を編集：

```yaml
- GF_SECURITY_ADMIN_PASSWORD=your_password_here
```

### 4. Docker Hubにログイン

Docker HubはIPアドレス単位でpullレート制限をかけている。VPSの場合、以前の利用者の使用履歴が残っていることがあり、初回でも制限に引っかかる場合がある。ログインすることで制限を回避できる。

[hub.docker.com](https://hub.docker.com) でアカウント作成後：

```bash
docker login
```

### 5. 起動

```bash
docker compose up -d
```

### 6. nginx + Let's Encrypt の設定

#### Certbotのインストール（未インストールの場合）

```bash
sudo apt install -y certbot python3-certbot-nginx
```

#### nginx設定ファイルを作成（port 80のみ）

```bash
# テンプレートからコピーしてドメインを設定
cp nginx/plugin-monitor.conf.example nginx/plugin-monitor.conf
sed -i 's/your.domain.example/実際のドメイン/g' nginx/plugin-monitor.conf

# plugin-monitorのファイルをsites-availableにシンボリックリンク
sudo ln -s $(pwd)/nginx/plugin-monitor.conf /etc/nginx/sites-available/plugin-monitor

# sites-enabledに有効化
sudo ln -s /etc/nginx/sites-available/plugin-monitor /etc/nginx/sites-enabled/plugin-monitor

# 文法チェックしてリロード
sudo nginx -t && sudo systemctl reload nginx
```

#### Certbotを実行（nginx設定が自動でHTTPS対応に書き換えられる）

```bash
sudo certbot --nginx -d your.domain.example
```

### 7. Grafanaへアクセス

`https://your.domain.example` をブラウザで開く。

- ユーザー名: `admin`
- パスワード: 手順3で設定したもの

ダッシュボードは `Plugin Nodes > XDC Plugin Node Monitor` に自動で読み込まれます。

### 8. SSL証明書の自動更新確認

nginx が稼働している環境では、Certbot の更新方式に `standalone` を使用しないでください。
`standalone` は認証用の一時 Web サーバーを TCP 80 番ポートで起動するため、nginx と競合して
自動更新に失敗します。

証明書の取得・再発行後は、renewal 設定が `nginx` になっていることを確認します。

```bash
sudo grep -H -E '^(authenticator|installer) *=' \
  /etc/letsencrypt/renewal/*.conf
```

各証明書について、次のように表示されれば正常です。

```ini
authenticator = nginx
installer = nginx
```

自動更新タイマーを有効化し、次回実行予定を確認します。

```bash
sudo systemctl enable --now certbot.timer
systemctl list-timers certbot.timer
```

最後に、本番と同じ更新経路をドライランで検証します。

```bash
sudo certbot renew --dry-run
```

`Congratulations, all simulated renewals succeeded` と表示されれば、自動更新は正常です。

証明書を失効後に再発行する場合や、既存の `standalone` 設定を `nginx` へ切り替える場合は、
nginx を停止せず、次の形式で対象の証明書を再発行します。

```bash
sudo certbot certonly --nginx \
  --cert-name your.domain.example \
  -d your.domain.example

sudo nginx -t
sudo systemctl reload nginx
sudo certbot renew --dry-run
```

更新に失敗した場合は、Certbot のログを確認します。

```bash
sudo journalctl -u certbot.service --since "30 days ago" --no-pager
```

## ファイアウォール設定（各Plugin NodeのVPS）

監視VPSのIPからのみ6689ポートを許可：

```bash
ufw allow from <監視VPSのIP> to any port 6689
```

## ダッシュボード内容

- **Node Status** — ノードの死活監視（UP/DOWN）
- **XDC Balance** — 各ノードのXDC残高（現在値・推移グラフ）
- **RPC Call Failure Rate** — RPCコール失敗率 (%)
- **RPC Dial Failure Rate** — 接続失敗率 (%)
- **DB Connections** — データベース接続数
- **Network Connectivity Failures** — ネットワーク障害累積カウント
- **Flux Monitor Reported Round** — ノード・ジョブ別の最新報告ラウンド
- **Withdrawable Rewards (PLI)** — ノード・ジョブ別の引き出し可能な報酬残高

## PLI報酬の監視

exporter は XDC RPC の `eth_call` で各 FluxAggregator の
`withdrawablePayment(nodeAddress)` を60秒ごとに読み取ります。初回取得は起動直後です。
報酬残高は、既存のラウンドパネルと同じ時間範囲・凡例で表示します。
引き出し後は残高が減るため、グラフの値は累積獲得額やラウンドごとの報酬額とは異なります。

監視VPSのリポジトリで、初回だけ設定ファイルを作成します。

```bash
cp -n reward-exporter/config.json.example reward-exporter/config.json
```

`reward-exporter/config.json` の `rpc` と `nodes` を設定してください。
各ノードの `node` と `nodeAddress` を1回だけ記述し、そのノードの `jobs` に
`job_spec_id` と `contractAddress` の組を1ジョブにつき1項目登録します。
既存のトップレベル `jobs` 形式も引き続き利用できます。1ファイルではどちらか一方を使用してください。

| キー | 設定値 |
| --- | --- |
| `node` | 既存の Prometheus 設定にある対象ノードの `node` ラベル |
| `nodeAddress` | 報酬を受け取るノードのウォレットアドレス |
| `job_spec_id` | 既存のラウンドメトリクスが返すジョブID。文字列で指定 |
| `contractAddress` | そのジョブの FluxAggregator コントラクトアドレス |

Grafana Explore で `flux_monitor_reported_round{job="plugin_nodes"}` を実行すると、既存のラベルを確認できます。
ウォレットとコントラクトの値は既存の `pliDatafeedJobs` の割り当て設定から転記できます。

稼働中のVPSでは、既存の `prometheus/prometheus.yml` の `scrape_configs` に次のジョブを追加します。
テンプレートから新規セットアップした場合は追加済みです。

```yaml
  - job_name: 'pli_rewards'
    static_configs:
      - targets: ['reward-exporter:9100']
```

```bash
docker compose up -d reward-exporter
docker compose up -d --no-deps --force-recreate prometheus
docker compose logs --tail=30 reward-exporter
```

Grafanaで **Plugin Nodes → XDC Plugin Node Monitor** を開きます。報酬パネルはラウンドパネルの直下にあります。
取得に失敗したノード・ジョブの報酬は欠測になり、Explore で
`pli_reward_poll_success{job="pli_rewards"}` を確認すると成功は `1`、失敗は `0` と表示されます。
ジョブ設定やRPCを変更した場合は `docker compose restart reward-exporter` で再読み込みします。

## 送信ウォレットのnonce監視

既存のexporterが、監視対象の送信ウォレットごとに XDC RPC の
`eth_getTransactionCount` で `latest` と `pending` を60秒ごとに取得します。
`reward-exporter/config.json` の `nodes` で、監視したいノードに `"nonceWallet": true` を追加します。
いずれかのノードに `nonceWallet` を指定すると、`true` のノードだけを監視します。
`false` またはキーを省略したノードも、報酬の取得は続けます。
送信元には `senderAddress` があればそれを使用し、省略時は `nodeAddress` を使用します。
同じ送信元を複数の有効なノードが共有している場合は、RPC取得をまとめ、Grafanaでは各ノード名で表示します。

既存のトップレベル `nonceWallets` は、どのノードにも `nonceWallet` がない場合に使われます。
どちらの項目もない既存設定は、従来どおり全ジョブの送信元を監視します。
設定変更後は `docker compose restart reward-exporter` で再読み込みします。

Grafanaの **Sending Wallet Nonces** は `node1-label / latest` と `node1-label / pending` のように表示します。
**Latest Nonce Status** にもノード名を表示します。
`latest` を正常に取得できている間に1時間変化がなければ、`pending` の値に関係なく警告します。
`latest` が変化した場合、取得に失敗した場合、exporterが再起動した場合は、次の正常な値から計測をやり直します。
送信予定のないウォレットも1時間変化がなければ警告されます。

既存のVPSでPrometheusの **Alerts** にも警告を出すには、`prometheus/prometheus.yml` の
トップレベルに以下を追加します。既存の `rule_files` があれば、その一覧にパスを追記します。
既存の `pli_rewards` スクレイプ設定はそのまま使用します。

```yaml
rule_files:
  - /etc/prometheus/rules/wallet-nonce.yml
```

更新したCompose定義でルールのマウントを確認し、設定を検証して反映します。

```bash
docker compose run --rm --no-deps --entrypoint /bin/promtool prometheus \
  check config /etc/prometheus/prometheus.yml &&
docker compose restart reward-exporter &&
docker compose up -d --no-deps --force-recreate prometheus
```

Prometheusの警告名は `PluginWalletLatestNonceStalled` です。

## Slackへのワーニング通知

Grafana管理のアラートルールで、XDC残高の低下や送信ウォレットのnonce停滞をSlackに通知します。

### Slackの通知先を登録

1. Slackアプリで **Incoming Webhooks** を有効にし、通知先チャンネルを選んでWebhook URLを発行します。 [Slackの設定手順](https://docs.slack.dev/messaging/sending-messages-using-incoming-webhooks/)
2. Grafanaの **Alerting → Notification configuration → Contact points** で接続先を追加し、連携先に **Slack** を選びます。接続先名（例 `plugin-monitor-slack`）とWebhook URLを入力します。
3. **Test → Send test notification** でチャンネルに届くことを確認し、**Save contact point** で保存します。 [GrafanaのSlack接続先設定](https://grafana.com/docs/grafana/latest/alerting/configure-notifications/manage-contact-points/integrations/configure-slack/)

Webhook URLは認証情報です。Grafanaの設定画面に入力し、Gitやチャットへの貼り付けは避けてください。

### アラートルールの共通設定

Grafanaの **Alert rules → New alert rule** でルールを作成します。
データソースにPrometheusを選び、各ルールのクエリを **Instant** に設定します。

| 項目 | 設定例 |
| --- | --- |
| Evaluation group and interval | `plugin-monitor` グループを作成または選択し、間隔を `1m` に設定 |
| Pending period | `None`（`0m`） |
| Keep firing for | `None`（`0s`） |
| Configure notifications | 作成したSlack contact pointを選択 |

**Preview** で対象と判定結果を確認し、**Save rule** で保存すると定期評価が始まります。 [Grafanaのアラートルール設定](https://grafana.com/docs/grafana/latest/alerting/alerting-rules/create-grafana-managed-rule/)

### Slack通知の間隔

Grafanaは通知グループごとに、初回送信、グループの状態変化、発報が続く場合の再通知を管理します。
アラートの評価を `1m` に設定していても、Slackへの再通知には別の間隔が適用されます。

| 項目 | 既定値 | 動作 |
| --- | --- | --- |
| Group wait | `30s` | 新しい通知グループができてから、初回通知を送るまでの待ち時間 |
| Group interval | `5m` | 初回通知後、同じグループで発報や復旧があった場合に、変更をまとめて通知する間隔 |
| Repeat interval | `4h` | グループの状態に変化がなく、発報が続いている場合に再通知する間隔 |

たとえば、XDC残高が閾値以下のまま、またはnonceが停滞したままなら、既定では初回通知後に約4時間ごとに再通知します。
同じグループの別ノードが発報した場合などは、Group intervalに従って再通知より先に状態変化が届くことがあります。
Repeat intervalはGroup interval以上とし、その整数倍に設定します。整数倍でなければGrafanaは次の整数倍に切り上げます。 [Grafanaの通知タイミング](https://grafana.com/docs/grafana/latest/alerting/fundamentals/notifications/group-alert-notifications/)

変更する場所は、ルールの通知先の指定方法で決まります。

- **Slack contact pointを直接指定している場合**は、対象ルールの編集画面で **Configure notifications** の通知タイミング設定を開き、値を変更して **Save rule** で保存します。 [Grafanaのアラートルール設定](https://grafana.com/docs/grafana/latest/alerting/alerting-rules/create-grafana-managed-rule/#configure-notifications)
- **通知ポリシーでルーティングしている場合**は、**Alerting → Notification configuration → Notification policies** で対象ポリシーを編集します。子ポリシーだけ変更する場合は **Override general timings** を有効にし、各間隔を設定して保存します。上書きしない子ポリシーは親の値を継承します。 [Grafanaの通知ポリシー設定](https://grafana.com/docs/grafana/latest/alerting/configure-notifications/create-notification-policy/)

### XDC Balanceの閾値

**XDC Balance (XDC)** パネルと同じ残高メトリクスを使い、指定したノード・アカウントの残高が閾値以下になったら通知します。

クエリの `node` は、[Prometheus設定テンプレート](prometheus/prometheus.yml.example) の
`scrape_configs` → `job_name: plugin_nodes` → `static_configs` → `labels.node` に対応します。
実際に使う値はVPSの `prometheus/prometheus.yml` で確認してください。
`labels.node` は表示・絞り込みに使う任意の名前で、取得先は `targets` で指定します。
以下は、`labels.node` に `validator.yourdomain` と `standard.yourdomain` を設定した2ノードを **5 XDC以下** で監視する例です。

```promql
eth_balance{job="plugin_nodes",node=~"validator[.]yourdomain|standard[.]yourdomain"} <= bool 5
```

条件は **0より大きい** にします。残高が5 XDC以下の系列は `1`、5 XDCを超える系列は `0` になり、系列ごとに判定されます。5 XDC未満で通知したい場合は `< bool 5` に変更します。

`=~` は正規表現でラベル値全体を照合し、`|` は「どちらか」を表します。
正規表現で `.` は任意の1文字にマッチするため、文字どおりのドットには `[.]` または正規表現の `\.` を使います。
PromQLの二重引用符内ではバックスラッシュもエスケープするので、後者は
`node=~"validator\\.yourdomain|standard\\.yourdomain"` と書きます。 [PromQLの文字列とラベルマッチャー](https://prometheus.io/docs/prometheus/latest/querying/basics/)

1ノードなら完全一致の `node="validator.yourdomain"` が簡単です。この場合、ドットのエスケープは不要です。
ウォレットアドレスで絞るには `account="対象アドレス"` を指定します。Grafana **Explore** で
`eth_balance{job="plugin_nodes"}` を **Instant** で実行すると、実際の `node` と `account` を確認できます。

### nonce停滞

**Latest Nonce Status** パネルが参照する停滞メトリクスを使い、各監視対象ウォレットの `latest` nonceが、正常に取得できている間に1時間以上変化しなければ通知します。

```promql
pli_wallet_latest_nonce_stalled{job="pli_rewards"}
```

条件は **0より大きい** にします。1時間の停滞はexporterが判定するため、GrafanaのPending periodは `None`（`0m`）のままで、値が `1` になった評価で発報します。

#### 1時間待たずにnonceアラートのSlack配信を確認

1. 本番ルールを複製し、名前に `[TEST]` を付けます。クエリを以下に置き換えます。`node` はnonce監視が有効なノード名を指定してください。

   ```promql
   pli_wallet_nonce_poll_success{job="pli_rewards",node="Validator Node",block_tag="latest"}
   ```

2. 条件は **0より大きい**、Pending periodは `None`、通知先は本番と同じSlack contact pointにして、**Save rule** で保存します。nonceを正常に取得できていれば値が `1` になり、次の評価で発報します。
3. Grafanaのルール一覧で **Firing**、Slackで `[TEST]` の通知を確認したら、テスト用ルールを停止します。発報から配信までは通知設定の **Group wait** などに応じた待ち時間があります。

このテストはメトリクスの評価からSlack配信までを確認します。1時間の停滞判定は本番ルールで使い続けます。
編集画面の **Preview** に出る **Firing** は評価結果のプレビューです。通知のテストにはルールの保存が必要です。
