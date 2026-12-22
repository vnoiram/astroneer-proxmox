# ASTRONEER 自前ビルド v0.21 — 独自ランチャー版（検証候補）

ゲームの起動・停止、PlayFab認証と古いロビーの登録解除・登録確認、管理コンソール（RCON、TCP 1234）、プレイヤー管理、ワールド切替、通知はこのキット独自のランチャー（`local/`、Python標準ライブラリのみ）が行う。設計にあたり **birdhimself/AstroTuxLauncher** の動作を参考にしたが、そのコードは含まない。非公式の配布済みコンテナ、ベースWineイメージ、DepotDownloader、pipの追加パッケージは使用しない。WineとSteamCMDは公式配布元から取得。amd64/x86-64限定、暗号化必須、3人用、UDP 7777固定、TCP 1234は外部公開しない。

**未検証の重要事項:** この配布物は実機で検証済みの完成イメージではない。Docker上で、公式SteamCMDによるゲーム本体（1.47.12.0）の取得と、Wine上の本物のAstroServer.exeを使って次を確認した: 初回起動と新規ワールド作成、既存データからの移行、管理コンソール（統計・プレイヤー一覧・区分の変更・切断・ホワイトリスト切替・ワールドの保存と切替）、正常停止（終了コード0）、2回目の起動、別領域への復元、稼働中バックアップ、手動・定期・異常終了後の自動再起動。ただしPlayFabへのロビー登録はゲームから届かない状態にし、模擬で代用している。本物のPlayFabはログインとサーバー一覧の取得だけを確認した。実PlayFabへの登録、3人の実接続（参加中のプレイヤーがいるときの切断・再起動の延期）、実Proxmoxの停止は利用環境で検証が必要。ゲーム本体は含めない。

## 0. 事前確認

- Proxmox: OCI Application Containerを利用できるVE 9.1以降、かつpve-container 6.1.0以上（OCI USER反映の最低条件、最新版の適用可能なセキュリティ修正を推奨）。まず隔離したDebian VM上のDocker（またはPodman）でテストする。VE本体にDockerやPodmanを入れない。OCI機能はTechnology Previewのため、問題があればDebian VM＋同じComposeを本番にできる。
- VM/CTの目安: 4 vCPU、6 GiB RAM（余裕があれば8 GiB）、1 GiB swap、OCI rootfs 12 GiB以上、/data 32 GiB以上。実ワールドにより増やす。ゲーム本体＋SteamCMD＋Wine prefix＋バックアップ＋更新時作業容量を考慮。空き5 GiBチェックは最低限であり、必要容量の保証ではない。
- 公開モード（既定）: グローバルIPv4を手動で調べる。動的IP回線では、v0.20追加のDDNS追従（§4「動的グローバルIP追従（DDNS）」）で変化に追従できる。PlayFab登録はグローバルIPで行い、参加はLAN IPv4:7777直打ちでもよい（ゲームは全インターフェースで待ち受ける想定。PublicIPはPlayFabへ広告するアドレス）。ルーターのWAN IPv4と外部から見えるIPの一致、UDP 7777の転送可否、MAP-E割当ポート、DS-Lite、CGNAT、二重NAT、NATループバックを確認。私用IPや100.64/10は指定不可。固定ポート7777が利用できない回線では公開モードをそのまま使えない。
- ローカルモード（LAN内のみ、v0.15追加）: `configure --local` で、CT/コンテナ自身の私用LAN IPv4（10/8、172.16/12、192.168/16）を `--public-ip` に指定できる。ルーターのポート転送・グローバルIP・NATループバックは不要。ループバック、CGNAT（100.64/10）、リンクローカル、グローバルIPはローカルモードでは指定不可。モードは `/data/network-mode` に保存され、`doctor`・起動・バックアップ/復元でも同じ判定を使う。既存データ（マーカーなし）は公開モードとして扱う。v0.16でローカルモードはPlayFabを完全にスキップする（稼働確認・ログイン・古いロビー解除・登録待ち・ロビー定期確認・ロビー消失再起動を一切行わない）。起動完了の判定はプロセス生存＋管理コンソールの統計・プレイヤー・セーブ一覧の実応答のみ（最大180秒、v0.17でTCP接続だけでは完了としないよう修正）。参加はゲームのサーバー一覧で `LAN IPv4:7777` を直打ちする想定。v0.18で、ゲーム本体（Wine経由）の標準出力・標準エラーは常時 `/data/logs/game-<日時>-<pid>.log` に保存され（従来はDEBUGログのみで、`LogDebugMessages` はポリシーで強制オフのため通常は捨てられていた）、異常終了時はゲーム自身のログ `/data/game/Astro/Saved/Logs/*.log` の末尾30行もlauncherログへ転記される。v0.19で、ログ探索先に `Saved/Crashes`・ゲームフォルダ・Wine prefix内 `AppData/Local/Astro/Saved/Logs` を追加し、出力もログも無いサイレント終了の次回起動だけ `WINEDEBUG=err+all,fixme-all` でWineエラーを `game-*.log` に残す（通常運用は静音のまま。手動指定は `ASTRO_WINEDEBUG=warn+all` 等）。`doctor` は移行データ診断（所有者・権限・書込可否、セーブファイル名、クライアント用 `Config/Windows` の混入、INIキー名のみ・パスワード値は出さない）を表示するので、そのまま貼ってよい。形式外の `.savegame`（`$日時` なし等）や大文字小文字だけ違うワールド名は起動前検証で拒否する。**未検証:** ゲーム本体自身がPlayFabへ登録しようとして失敗した場合にどう振る舞うか、LANクライアントがIP直打ちで実際に参加できるかは実機未確認。公開モードのPlayFab挙動は従来通り。
- Steam版を3人とも利用する前提。非公式自宅サーバーへのXbox/MS Store等の対応は別途確認。自分だけが使用権を持つIP:7777を使う。ランチャーは起動時に同一エンドポイントの古いPlayFabロビーを登録解除するため、別サーバーと同時に使わない。
- Windowsでゲーム終了後、`%LOCALAPPDATA%\Astro\Saved\SaveGames` を別場所にコピー。`.savegame`を使用。オリジナルは削除しない。

## 1. 自前イメージを構築

Debian 13等の検証VMでDocker EngineとCompose v2、Python 3.12以上、python3-yaml（audit/precheck.py用）、skopeoを準備（Docker公式インストール手順またはディストリビューション公式パッケージ）。Dockerを入れない場合は §1.1 のPodman、手元でビルドしない場合は §1.2 のGitHub Actionsを使う。展開した本ディレクトリで:

```bash
python3 -m unittest discover -s tests -v
# 任意: BASE_IMAGE=debian:trixie-slim@sha256:...、WINE_VERSION=...、STEAMCMD_SHA256=...を.envに追加
docker compose build --pull
```

ランチャーは `local/` の全ファイルをイメージの `/opt/astro/launcher/` に読み取り専用で入れるだけで、pipやvenvは使わない。ビルド後に `/opt/astro/packages.tsv`（Debianパッケージ一覧）を保管し、Trivy等で検査する。プロセス単位のテスト（`tests/test_run.py`）はroot・setpriv・Xvfb・tiniが必要なため、通常の開発機ではスキップされる。ビルドしたイメージ内で次のように実行すると、実際の起動入口とランチャーを模擬ゲーム・模擬SteamCMD・模擬PlayFabに対して動かす（外部には接続しない、約4分）。

```bash
docker run --rm --user 0 --entrypoint python3 -v "$PWD:/src:ro" -w /src/tests local/astroneer-upstream:0.21 -m unittest -v test_run
```

### 1.1 Podmanでビルドする（Dockerの代わり）

Podman（rootlessでよい）、Python 3.12以上、python3-yaml を準備する。skopeoとComposeは不要。Ubuntu 24.04公式パッケージのPodman 4.9.3で確認した。ビルドと書き出しは同じユーザーで行う（rootlessのイメージはそのユーザーにしか見えない）。

```bash
python3 -m unittest discover -s tests -v
# 任意の固定値は環境変数で渡す（build-image.shは.envを読まない）:
#   BASE_IMAGE=debian:trixie-slim@sha256:... WINE_VERSION=... STEAMCMD_SHA256=... ASTRO_ENGINE=podman sh build-image.sh
ASTRO_ENGINE=podman sh build-image.sh
podman run --rm --user 0 --entrypoint python3 -v "$PWD:/src:ro" -w /src/tests local/astroneer-upstream:0.21 -m unittest -v test_run
ASTRO_ENGINE=podman sh export-oci.sh
```

- `build-image.sh` は `podman build --format docker --no-hosts` で作る。Podman既定のOCI形式ではDockerfileの `SHELL`（bash＋pipefail）が無視されて `/bin/sh` で実行されるため（実際に確かめた）。`--no-hosts` を付けないと、Podmanはイメージに空の `/etc/hosts` を残す（付けるとDebian標準の localhost だけの `/etc/hosts` が入る。Docker版には `/etc/hosts` 自体が入らない。ランチャーは管理コンソールへ `127.0.0.1` で直接つなぐ。この差でゲームの動きが変わらないかは実機で確かめていない）。同じDockerfileをDockerとPodmanでビルドして書き出し、この `/etc/hosts` 以外は、設定（USER、ENTRYPOINT、環境変数、停止シグナル、ポート）と約2万3千個の全ファイルの所有者・権限が一致することを確かめた。書き出す `.oci.tar` はどちらも同じOCI形式（gzipレイヤー、タグ `0.21`）。
- Podmanでは、`BASE_IMAGE` に `debian:trixie-slim` のような短い名前を渡すと `docker.io/library/` を補って使う（Podmanの設定によっては短い名前を受け付けないため）。
- `ASTRO_ENGINE` を省くと、Dockerが入っていればDocker（Podmanも入っているときはDockerのデーモンが応答する場合だけ）、なければPodmanを使う。podman-dockerパッケージの `docker` コマンドはPodmanとして扱う。
- SELinuxが有効なホスト（Fedora等）では、テストの `-v` を `"$PWD:/src:ro,Z"` にする必要がある場合がある。
- §2以降の `docker compose` による運用はDocker前提で、Podman（podman compose等）では検証していない。Proxmoxへ移すだけなら手元でゲームを動かす必要はなく、既存のセーブは [PROXMOX.md §4.1](PROXMOX.md#41-既存データをctに置いて直接始めるdockerを経由しない) の手順でCTへ直接入れられる。

### 1.2 GitHub Actionsでビルドする（手元にDocker/Podmanが無い場合）

`.github/workflows/build-oci.yml` を同梱している。GitHubのランナー（ubuntu-24.04、amd64）で、ホスト側テスト・precheck・ビルド・イメージ内テスト（任意）・書き出し・`sha256sum -c` を行い、`.oci.tar` と `.sha256` をArtifactとして残す。

1. 自分のGitHubリポジトリ（非公開でよい）を作り、展開したこのフォルダの中身を、`.github/` がリポジトリの最上位に来るように置いてpushする。`data/`、`.env`、セーブは入れない（`.gitignore` で除外済み。pushする前に `git status` で確認する）。
2. リポジトリの Actions タブ → build-oci → Run workflow。engine（docker / podman）、任意の BASE_IMAGE・WINE_VERSION・STEAMCMD_SHA256、イメージ内テストの有無、保存日数（1〜90日、既定7日）を選ぶ。
3. 実行が成功したら、実行結果ページの Artifacts から `astroneer-upstream-0.21-oci-docker`（podmanを選んだ場合は `-podman`）をダウンロードして展開し、`sha256sum -c astroneer-upstream-0.21.oci.tar.sha256` を確認する。実行結果の Summary にも同じSHA256が出る。
4. 以降は [PROXMOX.md §2](PROXMOX.md#2-ociの準備とct作成) のとおりPVEへ転送し、PVE上でもSHA256を再確認する。

- 手動実行のみ（pushなどでは動かない）。権限は `contents: read` だけで、シークレット、レジストリへのログイン、イメージの公開は無い。actionsはコミットSHAで固定している（actions/checkout v7.0.1、actions/upload-artifact v7.0.2）。更新するときは公式リポジトリでSHAを確かめて差し替える。
- `.oci.tar` は約930 MiB（手元のPodmanビルドで実測。Wineやパッケージの版で変わる）。Artifactの保存容量と、非公開リポジトリのActions利用時間はGitHubのプランの枠から引かれるので、保存日数を短くするか、ダウンロード後にArtifactを削除する。公開リポジトリにすると他の人もArtifactを取得できる（ゲーム本体と秘密情報は含まない）。
- `.sha256` は同じランナーが作るため、転送中の破損は分かるが、作った人や中身の正しさの証明にはならない。
- ベースイメージはDocker Hubから取得する。取得回数の制限で失敗したときは、時間を置いて再実行する。
- イメージ内テストは模擬ゲーム・模擬PlayFabを使う。本物のゲームの起動・接続は確認しないため、§6の受入ゲートはCTまたは手元で別に行う。

## 2. データ準備・設定・初回起動

```bash
# 初回だけ。既存dataがあれば絶対に上書きしない。
# install -d の -o は末尾のディレクトリにしか効かないため、各階層を並べる。
sudo install -d -m 0700 -o 10000 -g 10000 data data/game data/game/Astro data/game/Astro/Saved data/game/Astro/Saved/SaveGames
# 下記は例。実ファイルのパスに置き換える（$をシングルクォートで保護）。
sudo install -m 0600 -o 10000 -g 10000 '/tmp/SAVE_1$2026.12.17-12.34.56.savegame' data/game/Astro/Saved/SaveGames/
docker compose run --rm astroneer configure \
  --public-ip '実際のグローバルIPv4' --owner '自分のSteam名' \
  --name 'ASTRONEER-3' --save 'SAVE_1'
# LAN内のみなら代わりに（IPはコンテナ/CT自身のLAN IPv4。DockerではホストのLAN IPでpublishされる点に注意）:
# docker compose run --rm astroneer configure --local \
#   --public-ip '192.168.10.50' --owner '自分のSteam名' --name 'ASTRONEER-3' --save 'SAVE_1'
docker compose run --rm astroneer doctor
docker compose run --rm astroneer update
docker compose up -d
docker compose logs -f
```

新規ワールドのみ `configure --new-world` を追加する（SaveGamesが空の場合に限る）。新規ワールドは、`--save` に別の名前を指定してもゲームが `SAVE_1` という名前で作った（1.47.12.0で確認）。ゲームは起動時に設定ファイルを書き直し、既定値と同じ項目（ConsolePort、Port、net.AllowEncryption など）を消すが、消えた項目は既定値として扱う。既存ワールド名はファイルの `$` より前。ゲームが認識する日付形式が違う場合、安易にリネームせず実データを確認。`configure`はINIを編集する。ゲームパスワード、ConsolePassword、ServerGuidは初期生成され、既存値は維持する。所有者変更時のみOwnerGuidを空にする。個人情報・認証情報を含むログ/バックアップは非公開にする。

更新・起動の両方で専用Xvfb・停止監督・同一データ排他ロックを使用する。更新終了コード0だけでは成功とせず、ランチャーによる `update.failed` の解除、ゲーム実行ファイル・バージョンファイル（空でない1行目）を確認する。更新失敗後は明示再試行。`doctor` は新規ワールド状態を既存に切り替えない。登録未確認または正常終了未確認のままランチャーが終了コード0で終わっても、起動入口は異常終了として扱う。

起動時の流れ（公開モード）: PlayFabの稼働確認 → Wine prefixの初期化（`WineBootTimeout`、既定120秒） → サーバー自身のIDでPlayFabにログイン → 同じ `公開IP:7777` に残った古いロビーを登録解除 → AstroServer.exe起動 → ゲーム自身が新しいロビーを登録したことをPlayFabの一覧で確認（起動から15秒以上後、600秒上限、取得失敗時は間隔を広げて再試行） → 管理コンソールに接続。登録マーカーは起動時の観測であり、オンライン状態の保証ではない。稼働中は5分ごとにロビーの有無だけを確認し、見えなくなったら通知する（再登録はゲーム自身が行う）。2回続けて見えなければ、参加者がいないときに再起動する（§4、`RestartWhenUnlisted`）。ゲームが異常終了したとき、または登録が確認できなかったときは、30秒後に自動で起動し直す（1時間に3回まで。超えたら止まるのでログを確認する。`AutoRestartOnCrash = false` で無効）。設定エラーなど起動前の失敗では起動し直さない。前回のゲームがまだポートを使っていれば、最大75秒待ってから起動する。`docker compose exec astroneer astro-local doctor` とログ確認。パスワード確認は `docker compose exec astroneer astro-local password`。ローカルモードではPlayFabの稼働確認・ログイン・古いロビー解除・登録確認・ロビー定期確認をすべて省略し、Wine prefix初期化→AstroServer.exe起動→管理コンソール応答で起動完了とする。外部UDP7777を転送する前に、管理用TCP1234が外部・LANの他端末から届かないようファイアウォールを設定。Dockerホストはゲームポートのみpublish。共用DockerネットワークからもRCONに近づけないよう隔離する。

### 既存データからの移行

別の方法で動かしていたサーバーやワールドを、このキットへ移す手順。古いサーバーは先に完全に止め、以後も同時に起動しない（同じ `ServerGuid` と `公開IP:7777` を二つのサーバーが使うと、ロビー登録が互いに消し合う）。元のフォルダは消さず、コピーを使う。

| 移行元 | コピーするもの |
|---|---|
| Windowsの専用サーバー（AstroServer.exe直接、AstroLauncher） | サーバーフォルダの `Astro\Saved\SaveGames\*.savegame` と `Astro\Saved\Config\WindowsServer\AstroServerSettings.ini` |
| AstroTuxLauncher（Linux＋Wine） | `AstroServerPath` 配下の `Astro/Saved/SaveGames/*.savegame` と `Astro/Saved/Config/WindowsServer/AstroServerSettings.ini` |
| 他のDockerイメージ | マウントしていた `Astro/Saved` 相当のフォルダから、上と同じ2種類 |
| ゲーム内の自分でホスト（Steam版） | `%LOCALAPPDATA%\Astro\Saved\SaveGames\*.savegame` だけ（設定ファイルはない） |
| このキットの別の場所・旧版 | `astro-local backup` のアーカイブを `restore` で戻す（§4の再取得の手順と同じ） |

`Engine.ini` とログ（`Saved/Logs`）はコピーしない。ポートと暗号化は `configure` が書く。ワールド名は移行元のINIの `ActiveSaveFileDescriptiveName`、なければ最新の `.savegame` のファイル名の `$` より前の部分。

```bash
# 1. 置き場所を作る（既存dataがあれば上書きしない）
sudo install -d -m 0700 -o 10000 -g 10000 data data/game data/game/Astro data/game/Astro/Saved \
  data/game/Astro/Saved/SaveGames data/game/Astro/Saved/Config data/game/Astro/Saved/Config/WindowsServer
# 2. コピー（パスは例。同じワールドの .savegame はすべてコピーする）
sudo install -m 0600 -o 10000 -g 10000 /path/to/old/SaveGames/*.savegame data/game/Astro/Saved/SaveGames/
sudo install -m 0600 -o 10000 -g 10000 /path/to/old/AstroServerSettings.ini data/game/Astro/Saved/Config/WindowsServer/
# 3. 設定（--new-world は付けない。--save は移行元のワールド名）
docker compose run --rm astroneer configure --public-ip '実際のグローバルIPv4' --owner '自分のSteam名' \
  --name 'ASTRONEER-3' --save '移行元のワールド名'
docker compose run --rm astroneer doctor
docker compose run --rm astroneer update
docker compose up -d
# 4. 確認
docker compose exec astroneer astro-local console info
docker compose exec astroneer astro-local console savegame list
docker compose exec astroneer astro-local password
```

`configure` が移行元のINIで残すもの: `ServerGuid`、プレイヤーの区分（`PlayerProperties`、ホワイトリスト・管理者）、`DenyUnlistedPlayers`、16文字以上のゲームパスワードと管理パスワード。短いパスワードや空欄は作り直すので、新しいゲームパスワードを `astro-local password` で確認して参加者に伝える。上書きするもの: 公開IP、所有者名、サーバー名、有効ワールド、最大3人、管理ポート1234、自動保存5分、ゲーム側バックアップ30分。所有者名を変えた場合だけ `OwnerGuid` を空にする。改行コードがCRLFのINIもそのまま扱える。

`doctor` で止まったときの主な原因: `Expected existing save missing or empty` は `--save` の名前と `.savegame` の名前が合っていない。所有者やパーミッションの誤りは、上の `install` をやり直す。INIを手で直した場合は `configure` をもう一度実行する。起動後、`info` のワールド名と `savegame list` に移したワールドがあること、ゲーム内で建物・アイテム・各プレイヤーの進行が残っていることを確かめ、`docker compose stop -t 240` のあと `backup` で `confirmed-stop` のバックアップを作る。

Proxmoxでは、ファイルをCTに `pct push` で送り、CT内で `astro-local import` してから同じ `configure` を行う（Dockerを経由しない。[PROXMOX.md §4.1](PROXMOX.md#41-既存データをctに置いて直接始めるdockerを経由しない)）。

上の手順は、Windows形式のフォルダ（CRLFのINI、短いパスワード、登録済みプレイヤー1人）を本物のゲーム（1.47.12.0）で移行して確認した。`ServerGuid` とプレイヤーの区分が残り、パスワードは作り直され、ポートは7777になり、正常停止と確認済みバックアップまでできた。

## 3. 接続・管理コンソール

ゲームのServer ListからグローバルIPv4:7777を指定（ローカルモードではLAN IPv4:7777）。LANからも同一アドレスで接続できるか確認。友達が入れるが自分だけ入れないならNATループバックを疑う（ローカルモードではポート転送自体が不要）。

サーバーを止めた状態で、公開IP:7777へ送ったUDPがこのサーバーに戻ってくるかを確かめられる（外部のサービスは使わない）。

```bash
docker compose stop -t 240
docker compose run --rm --service-ports astroneer netcheck
docker compose up -d
```

`OK` ならポート転送とNATループバックの両方が働いている（ローカルモードでは、設定したLANアドレスがこのホストに届くことだけを示す。別LAN端末からの参加確認が別途必要）。戻ってこない場合は、ルーターがUDP 7777を転送していないか、NATループバックがない（その場合LAN内の人はLANのアドレスで接続する）。どちらかは別回線からの接続で見分ける。外部からの試験は別回線で行う（TCPポートチェッカーでUDP成功を断定しない）。クライアントの暗号化無効化は標準では不要。旧記事の無効化回避策を適用しない。

```bash
docker attach "$(docker compose ps -q astroneer)"
```

ランチャーの対話式コンソールに入る。Docker attachからの離脱はCtrl+P, Ctrl+Q。Ctrl+Cは停止要求になるため注意。

attachせずに1つずつ実行することもできる。結果はそのまま表示される。

```bash
docker compose exec astroneer astro-local console info
docker compose exec astroneer astro-local console player set "名前" admin
```

これはコンテナ内のUNIXソケット（`/tmp/astro-console.sock`、権限0600、同じユーザーかrootからだけ受付）を使い、ネットワークには出ない。Proxmoxでは `pct exec 150 -- setpriv --reuid=10000 --regid=10000 --clear-groups /usr/local/bin/astro-local console info`。

| コマンド | 内容 |
|---|---|
| `help` | コマンド一覧 |
| `info` | ビルド、ワールド、人数、ホワイトリスト、パスワード有無、平均FPS |
| `list [区分]` | 接続中のプレイヤー（区分: unlisted, blacklisted, whitelisted, admin, pending, owner） |
| `player get 名前` / `player set 名前 区分` | プレイヤーの区分の確認・変更（設定できる区分: unlisted, blacklisted, whitelisted, admin） |
| `kick 名前` | 接続中のプレイヤーを切断 |
| `whitelist enable` / `disable` / `status` | 未登録プレイヤーの拒否を切替・確認 |
| `savegame list` / `save [名前]` / `load 名前` | ワールド一覧、保存、切替（切替は有効ワールド名が変わったことを読み直して確認） |
| `backup` | 保存を確認してから、止めずにバックアップを作る |
| `restart` | 保存を確認して正常停止し、5秒後に起動し直す |
| `shutdown` | 保存を確認してから正常停止（コンテナも止まる） |

空白を含む名前は `"..."` で囲む。`savegame new` はWineでサーバーが落ちる既知の問題があるため受け付けない。新規ワールドはゲーム内で作る。ランチャーは外部へ通知を送らない。起動、登録、参加・離脱、保存、ワールド変更、コンソール操作、再起動、稼働中バックアップ、停止、異常終了は、ログと `data/logs/events.jsonl`（1行1件のJSON、5 MiBで1世代ローテーション）に記録する。Webhook等の外部送信やステータス送信の設定は起動前に拒否する。ランチャーのログは `data/logs/launcher-*.log`（最新10件）。管理コンソールのパスワードはログに出さない。設定変更や稼働中切替を行った場合も、次回の起動で実際のINIを検証する。

## 4. 停止・バックアップ・更新

```bash
docker compose stop -t 240
docker compose run --rm astroneer doctor
docker compose run --rm astroneer backup
# ゲーム更新は停止中に明示的に行う
docker compose run --rm astroneer update
docker compose up -d
```

停止要求を受けると、ランチャーは管理コンソールで保存を要求し、対象ワールドの保存ファイルの内容が変化したことを観測してから正常終了（DSServerShutdown）を要求する。コンソール接続が切れていれば15秒まで再接続を試み、停止要求から90秒で終わらなければWineのプロセスを強制終了して `unverified` とする。保存確認や正常終了が観測できない場合、バックアップは `unverified`。正常停止と保存確認の両方がある場合のみ `confirmed-stop`。ファイルの変化は完全性や復元成功の証明ではない。必ず別のデータ領域への復元とゲーム内内容の確認を行う。各種別7世代。停止前の更新は拒否（同一データロック）。SteamCMDが終了コード0でも失敗文を出した場合、容量不足、タイムアウト、キャンセル時は `update.failed` を残す。明示 `update` が成功するまで起動しない。部分更新からのロールバックはゲームのバージョンも含め、事前にVM/CT全体のスナップショットまたはバックアップを用意する。

### 自動再起動・定期再起動・稼働中バックアップ

`data/launcher.toml` で設定する。停止中に編集し、所有者10000・権限0600のままにする（`sudo ls -l data/launcher.toml` で確認）。次の起動（`restart` を含む）から反映される。`configure` をやり直してもここに書いた値は残る。

| 設定 | 既定値 | 内容 |
|---|---|---|
| `AutoRestartOnCrash` | `true` | 異常終了や登録未確認のあと30秒で起動し直す（1時間に3回まで） |
| `AutoRestartAt` | `""` | 毎日この時刻（`"04:00"` の形）に再起動する |
| `AutoRestartEveryHours` | `0` | N時間ごとに再起動する（0.1〜168、0で無効）。`AutoRestartAt` と両方あれば、その時刻を基準にN時間ごと |
| `TimeZone` | `""` | `AutoRestartAt` のタイムゾーン（例 `"Asia/Tokyo"`）。空ならコンテナの `TZ`（Composeでは `.env` の `TZ=Asia/Tokyo`、未設定ならUTC） |
| `RestartWhenUnlisted` | `true` | PlayFabの一覧から消えた状態が2回続けて（5分おきの確認）見つかったら再起動する |
| `BackupIntervalMinutes` | `60` | N分ごとに保存を確認してから、止めずにバックアップを作る（0で無効） |
| `BackupKeepCount` | `72` | 稼働中バックアップを残す数（古いものから消す。停止時のバックアップは別に7世代） |

定期再起動と一覧から消えたときの再起動は、参加中のプレイヤーがいる間は延期し、全員抜けたら行う。プレイヤー一覧が取れない間も延期する。ただし管理コンソールの応答が30分以上途絶えた場合（ゲームが固まった可能性）は、人数が分からなくても再起動する（直前の保存は確認できない）。稼働中バックアップは `data/backups/*-live.tar.gz`。バックアップ中にゲームが保存した場合は作り直す（2回続けば見送る）。ワールドが大きい場合は保存先の容量に注意する。`shutdown` やコンテナの停止では再起動しない。

Proxmoxでは環境変数を足さず、`TimeZone` を使う。

### 動的グローバルIP追従（DDNS、v0.20追加）

公開モードで、グローバルIPv4が変わる回線向け。iniの `PublicIP` が古いままだと、ゲーム本体のPlayFab登録が失敗して自己終了する可能性があるため、現在のグローバルIPv4を定期取得し、変わっていたら追従する。既定は無効（有効化しない限り外部へIP取得に行かない）。ローカルモードでは使わない（`configure --local` で自動的に無効化される）。

```bash
# 有効化（--public-ip には今のグローバルIPv4を指定する。以後は追従する）
docker compose run --rm astroneer configure \
  --public-ip '今のグローバルIPv4' --owner '自分のSteam名' \
  --name 'ASTRONEER-3' --save 'SAVE_1' --ddns
# 任意: 確認間隔（分、既定10）と取得先URL（httpsのプレーンテキスト応答、複数指定可）
#   --ddns-interval-minutes 5 --ddns-check-url 'https://example.com/ip'
docker compose run --rm astroneer doctor        # 設定IPと取得IPの差分を表示
docker compose run --rm astroneer ddns check    # 今すぐ取得して比較だけ（変更しない）
docker compose run --rm astroneer ddns apply    # 停止中にiniへ即反映
docker compose up -d
```

動作:
- 起動時: ゲーム起動前に現在のグローバルIPv4を取得し、iniと違えば書き換えてから起動する。取得失敗時は設定済みアドレスのまま起動する（落とさない）。
- 稼働中: `CheckIntervalMinutes`（既定10分）ごとに取得する。変化を検出したら新しいアドレスを記録し、**プレイヤーがいないときだけ**再起動する（参加中・人数不明・プレイヤー一覧が古い（コンソール応答が途絶えた）間は延期し、全員抜けたら再起動）。ただしコンソールの応答が30分以上途絶えた場合は、定期再起動と同じく人数が分からなくても再起動する。起動時にiniへ書き込めなかったアドレスでは、同じ理由の再起動を繰り返さない（ログに警告が出るので、iniの所有者・権限を直してから再起動する）。iniの書き換えは再起動後の起動時に行う（稼働中に書き換えても、ゲームが終了時に設定を書き戻すため）。
- 取得先は既定で `https://api.ipify.org`、`https://icanhazip.com`、`https://ifconfig.me/ip` を順に試し、グローバルIPv4として妥当な最初の応答だけを使う（私用IP・CGNAT・HTML等は無効として次へ）。`--ddns-check-url` で差し替えられる。すべて失敗したら現状維持。
- 設定は `data/ddns.toml`（権限0600。group/other読取可だと `doctor` と起動ログで警告する）。`configure` をやり直しても保持される（無効化した `[cloudflare]` セクションとトークンも保持）。未知のキー・テーブルは打ち間違いとして拒否する。無効化は `configure --no-ddns`。取得先のリダイレクトはhttps先のみ許可し、Cloudflare APIへのリダイレクトは許可しない。
- `doctor` はDDNS有効時のみ取得して、設定IP・取得IP・差分の有無を表示する。

Cloudflare DNSのAレコード更新（任意）: `data/ddns.toml` に次を追記する（停止中に編集し、所有者10000・権限0600を保つ）。IP変化の検出時と起動時適用時に、レコードを新しいアドレスへ更新する（TTL 60、プロキシ無効）。更新失敗は警告のみで、ini追従とサーバー稼働には影響しない。

```toml
[cloudflare]
Enabled = true
ZoneId = "ゾーンID"
RecordId = "DNSレコードID"
RecordName = "astro.example.com"
ApiTokenFile = "/data/cloudflare-token"
# ApiToken = "..." でもよいが、トークンファイル推奨
```

APIトークンは、対象ゾーンのDNS編集だけに絞ったものを発行する。トークンはログ・`doctor` 出力に出さない。`ddns.toml` とトークンファイルはバックアップアーカイブに含めない（復元先では再設定する）。Cloudflare TunnelはUDPのゲーム通信を通せないため、この用途では使わない。

注意: DDNS追従はiniの広告アドレスを新しくするだけで、ルーターのUDP 7777転送が不要になるわけではない（外部から参加する場合）。LAN内からLAN IPv4直打ちで参加するだけなら転送は不要だが、PlayFab登録・到達性チェックで転送が要るかどうかは実機未確認。

### 更新成功表示なのにゲームが古い場合（別OSSでも報告あり）

`appmanifest_728470.acf` が古い場合、SteamCMDの成功表示だけでは最新ゲームであると保証できない。`data/game/build.version` と、実際のクライアント・サーバーのバージョンおよび接続を照合する。`find data/game data/steamcmd -name appmanifest_728470.acf` でメタデータの位置を確認してもよい。`validate` を毎回実行しているが、それだけで古いメタデータ問題を必ず回避できるわけではない。

再取得が必要なら、既存領域を破壊せず、別の空データ領域で行う。先に正常停止と確認済みバックアップを別ストレージにコピーする。別Composeプロジェクト/ディレクトリに同じv0.21の設定を用意し、空のdataをUID10000で作成、`astro-local restore`（Composeでは `docker compose run --rm astroneer restore /data/restore.tar.gz`）でアーカイブを復元する。`update` で新規取得し、旧サーバーを停止したまま接続・進行・保存を検証する。旧データの削除は不要。新旧の同時起動は禁止。具体的には後述のOCI移行と同じくSaved・設定を復元し、ゲーム本体とSteamCMDは再取得する。ZIPやゲームの全ボリュームを消す操作は自動化しない。

### ヘッドレス起動と接続の確認

起動時にローカル専用Xvfb（TCP待受なし・ランダムcookie認証）を自動生成し、ランチャーとWineにDISPLAY/XAUTHORITYを渡す。SIGTERMはランチャーへ転送し、終了までXvfbを維持する。200秒で監督処理が強制停止に移る場合は保存未確認として扱い、原因を調べる。`Failed to create window` が出る場合はXvfb起動ログ・権限・Wineを確認。ゲームは `wine AstroServer.exe -log` で起動する（Shipping実行ファイルの直接起動は使わない）。

`Astro/Saved/Logs` の現在の起動分に `IpNetDriver listening on port 7777` に相当するログがあるか確認。古いログは根拠にしない。ローカルUDP待受、PlayFab登録、別回線からの実ゲーム接続は別々の確認項目。ログの存在だけでオンラインと判定しない。ログには秘密情報が含まれうるので公開しない。

## 5. OCIをProxmoxへ移行（受入試験後のみ）

専用の **[PROXMOX.md](PROXMOX.md)** を使用する。既存のワールドは、DockerでのバックアップをCTで `restore` する方法（§4）と、移行元のファイルをCTに直接置いて取り込む方法（§4.1）のどちらでもよい。v0.6以前のProxmox手順は使わない。CTのUSER、PID 1、/dataマウント、停止時間、管理ユーザーの環境、RCON遮断、バックアップと別CT復元を個別に試験する。付属の `proxmox/check.py` は読み取り専用の補助チェック。実ネットワークやゲームの正常性を証明するものではない。

### 5.1 Proxmox Firewall（必須・CT起動前）

専用CTの受信ポリシーは DROP、送信は ACCEPT（初期動作確認用）。ゲーム用 **UDP 7777** だけを明示許可し、管理用 **TCP 1234** は遮断する。公開モードではルーターにもUDP 7777のみをCTへ転送する（ローカルモードでは転送しない。CTのFWでUDP 7777をLANから許可し、TCP 1234は遮断する点は同じ）。RCONをLAN/WANへ公開せず、管理は `pct console` で行う。Dockerのports指定はOCIに引き継がれない。

新規専用CTのGUIで Firewall → Options を開き、Enable=Yes、Input Policy=DROP、Output Policy=ACCEPT を設定。Firewallのルール一覧で上から次の2行を登録（両方Enable、Source/Destination/Interfaceは指定なし、D.Portにポート番号）。

| Direction | Action | Protocol | D.Port |
|---|---|---|---|
| IN | DROP | tcp | 1234 |
| IN | ACCEPT | udp | 7777 |

同じ内容のPVE設定ファイルを `proxmox/ct-firewall.example` に同梱している。

```ini
[OPTIONS]
enable: 1
policy_in: DROP
policy_out: ACCEPT

[RULES]
IN DROP -p tcp -dport 1234
IN ACCEPT -p udp -dport 7777
```

Datacenter Firewallが有効で、CTのNetwork → net0 のFirewallチェックがONであることも確認する。Datacenterが無効な場合、共有ホスト全体に影響するため、既存の管理アクセスと他ゲストの設定を確認してから管理者が有効化する。このキットは自動で有効化しない。

CT起動前にPVEホストで `python3 proxmox/check.py 150` を実行（150は実際のCT IDに変更）。公式FWコンパイルと実際のバックエンド状態も確認する。起動後、CT内部からRCONに接続できること、別LAN端末からTCP 1234が接続不可であること、外部回線からゲームに参加できることを確認する。確認前にWAN転送・自動起動を有効化しない（WANゲーム参加試験のときだけUDP転送を設定し、失敗時は戻す）。詳細なコマンド、IPv6確認、既存ルールとの競合、VLANによる隔離は [PROXMOX.md §3](PROXMOX.md#3-ファイアウォール起動前) を参照。

## 6. 受入ゲート（全項目が通るまで本番扱いしない）

1. 実ゲームの管理コンソールで、参加中のプレイヤーに対する `list`・`kick` の応答がランチャーの想定どおりか（応答文が違う場合はログに「unexpected reply」と出る）。参加者がいる間に定期再起動が延期されるか。
2. Docker/Podmanビルド・パッケージ/脆弱性確認・非rootで動作。暗号化対応Wine/GnuTLSを検証。
3. 初回取得、SteamCMD更新、更新不要、故意の更新失敗と明示再試行。
4. PlayFabで新規ロビー登録、RCON、3人参加・離脱・再参加、LAN/WAN別。古い登録の残存・復旧は自己所有のエンドポイントでのみ確認。
5. オリジナルのコピーで建物・アイテム・各プレイヤーの進行を確認。セーブ・正常停止・再起動・別領域復元。実ゲームの保存フォーマット/文字コードを確認。
6. OCIのPID1/停止シグナル/UID/GID/マウント/復元を確認。Dockerと同条件で比較。PVE Firewallの設定・公式コンパイル・実通信の受入試験（§5.1 / PROXMOX.md §3）も必須。
7. CVEスキャンとログの秘密情報の確認後に自動起動を有効化。

## 7. ライセンス・資料

キット全体（ランチャーを含む）は `LICENSE` のMIT。ランチャーの動作は birdhimself/AstroTuxLauncher（GPL-3.0）を参考に設計したが、そのソースコードは含まず、独自に書いた。管理コンソールとPlayFabのやり取りは、公開されている資料（AstroneerRconClientの説明、PlayFab REST APIリファレンス、Astroneer公式の専用サーバー説明）に従う。ゲーム自体はSystem Eraの利用条件に従う。本READMEを優先。


## 追加：v0.10 二重監査と実機のリリース条件

`audit/precheck.py` は簡易的な独立静的チェックであり、正式ツールそのものではない（PyYAMLはDebian公式パッケージ `python3-yaml` を利用）。

```sh
python3 audit/precheck.py
python3 -m unittest discover -s tests
```

正式ツールを導入済みの隔離した検証VMで実行する。ツールの導入方法は各公式配布元に従い、可能な限りバージョンを固定する。

```sh
python3 audit/official_audit.py source --project . --out ../audit-source-v14
# 実ビルド後に実行
python3 audit/official_audit.py image --project . --out ../audit-image-v14
```

出力先には秘密情報を含み得るため外部公開しない。`official_audit.py` は欠落ツール・未検証項目をPASSにしない。手動確認項目も残るため全件完了するまで終了コードは非ゼロとなる。実イメージのパッケージのCVE、ゲーム取得後のデータ・実行環境、Proxmox側の公式検査は別に必要。

本番ビルド前は `.env` にレビュー済みDebian公式Digest、Wineパッケージバージョン、信頼できる経路で確認したSteamCMD SHA256を設定することを推奨する。初回検証のため既定値は維持したが、未設定は安全性監査の残存課題である。自分で取得した同じファイルのSHA256をそのまま信頼しても真正性の証明にはならない。aptの全依存固定は未完（pipは使用しない）。

OCIエクスポートはGNU coreutils（`ln -T`）とハードリンクをサポートするローカルファイルシステム上で実行する。Dockerからはskopeoで、Podmanからは `podman image push` で書き出し、どちらもアーキテクチャamd64とユーザー10000:10000を確かめてから行う（Podmanは確かめたイメージIDをそのまま書き出す）。`official_audit.py image` はDockerのイメージだけを対象にしている。既存出力は上書きしない。`.tar` と `.sha256` が両方存在し、終了コード0かつ `sha256sum -c` が成功した場合にのみProxmoxへ転送する。二つのファイルを一括原子的に公開するわけではない。
