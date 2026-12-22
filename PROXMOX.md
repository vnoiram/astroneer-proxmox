# Proxmox OCI専用手順・レビュー v0.21（検証候補）

v0.6のレビュー結果に基づく改訂。v0.16でゲーム制御はキット独自のランチャーに置き換えたが、PVE側の手順は変わらない。PVE本体での実行試験は未実施（§4.1の手順は、空の /data を持つCTを模したDockerコンテナで、pct exec 相当の環境を空にした実行により本物のゲームで確認した）。READMEのDocker側受入試験を先に行うことを推奨する。Dockerを使わない場合（PodmanやGitHub Actionsでビルド）は、イメージ内テスト（模擬ゲーム）までを済ませ、実ゲームでの確認はCTで行う（README §1.1、§1.2）。CT 150、local-lvm、vmbr0、192.168.10.50/24等は例であり、空きID、ストレージ、ネットワークを自分の環境に合わせる。共有のPVEホストや既存CTの設定を自動変更しない。

## 1. PVEバージョンと構成の判定

PVEノード上で `pveversion -v`、`dpkg-query -W pve-container`、`uname -m` を確認。PVE 9.1でOCIが導入されたが、pve-container **6.1.0** で初めてOCI USERの引継ぎが記録されている。6.1.0は機能面の最低条件であって安全な最新版の意味ではない。最新の適用可能なPVEセキュリティ修正を利用する。6.1.1にはbind mountの属性引継ぎ除外修正がある。amd64/x86_64専用。旧版を使うために特権CTへ変更しない。`dpkg --compare-versions "$(dpkg-query -W -f='${Version}' pve-container)" ge 6.1.0` が失敗すれば中断する。

## 2. OCIの準備とCT作成

Docker（README §1）でビルドして接続・停止・復元を確認するか、Podman（README §1.1）でビルドしてイメージ内テストを通してから `sh export-oci.sh`（エンジンは自動判別。明示するなら `ASTRO_ENGINE=podman sh export-oci.sh`）。GitHub Actionsでビルドした場合は、ダウンロードしたArtifactの `.oci.tar` と `.sha256` をそのまま使う（README §1.2）。生成ファイルをPVEへ転送し、PVE上でSHA256を再確認。Templateストレージに `.oci.tar` をアップロード（Docker save形式ではなくOCI archive）。`pveam list local`で識別子を確認。Create CTを使用、開始しない。

- Unprivileged=1、4 cores、memory=6144 MiB、swap=1024 MiB、rootfs 12 GiB以上。`mp0` はPVE管理ストレージで `/data`、32 GiB以上、backup=1、rw。別ファイルシステムとしてマウント。ホストbind、NFS/SMBの直接マウント、独自idmapは今回の検証範囲外。
- net0のみ、host-managed=1、firewall=1、固定IPv4/CIDR＋gateway、DNS設定確認。Debian slimにはsystemdや独自のネットワーク管理がない。不要なIPv6公開・追加NICは作らない。
- Start at boot=OFF、HA未登録、Nesting/Keyctl/FUSE/Mknod=OFF、デバイスパススルー無し、既定AppArmor/seccomp維持。Composeのcap_dropやno-new-privilegesはOCIに自動移植されるわけではない。分離性が最優先ならVMを利用。
- CT作成後 `pct config 150 --current 1` を確認。entrypoint `/usr/bin/tini -- /usr/local/bin/astro-local run`、cmode console、lxc.init.uid/gid 10000、lxc.init.cwd `/`、lxc.signal.halt SIGTERM、unprivileged 1、ostype unmanagedが本構成での期待値。バージョンにより表現が違うなら実装の仕様確認を先に行う。設定を手書きして強制通過させない。
- `pct set 150 --startup order=3,up=20,down=300`（orderは他ゲストとの依存に合わせる）。ホスト側のstopallやsystemdの制限も確認し、計画停止で十分な猶予があることを確認。単体の`pct shutdown --timeout`だけではホスト全体停止時の保証にならない。

## 3. ファイアウォール（起動前）

### 3.1 新規専用CTに適用するルール

CTを停止したまま設定する。既存CTやクラスタ全体の設定は自動変更しない。`proxmox/ct-firewall.example` は次の内容。

```ini
[OPTIONS]
enable: 1
policy_in: DROP
policy_out: ACCEPT

[RULES]
IN DROP -p tcp -dport 1234
IN ACCEPT -p udp -dport 7777
```

GUIで以下を設定（名称は表示言語によって異なる）。

1. Datacenter → Firewall → Options の Firewall が有効か確認する。無効なら既存の管理アクセス（8006/SSH等）、ノードや他ゲストのルール、保守用コンソールを事前確認してから管理者が有効化する。クラスタのFWをこのCTのために無条件で有効化しない。
2. 対象CT → Network → net0 → Edit → Firewall にチェック。IP/bridge等の既存値は保持する。
3. 対象CT → Firewall → Options → Enable=Yes、Input Policy=DROP、Output Policy=ACCEPT。
4. 対象CT → Firewall のルール一覧に、上から順に以下を登録。どちらもEnableをON、Source/Destination/Interfaceは空、D.Port欄を使用。S.Port欄ではない。

| Direction | Action | Protocol | D.Port |
|---|---|---|---|
| IN | DROP | tcp | 1234 |
| IN | ACCEPT | udp | 7777 |

この例は新規専用CT向け。広範なACCEPTやSecurity Groupが先にある既存ルールへ単純に追記しない。既存ファイルを上書きしない。PVEの標準的な戻り通信・システム例外は存在するため、すべての受信パケットがこの2行だけで処理されるという意味ではない。CT設定ファイルの場所は `/etc/pve/firewall/<CTID>.fw`。配布テンプレートはGUIで入力する値の参照用で、共有ホストのFWを書き換えるインストーラは同梱しない。

### 3.2 PVE公式ツールと付属チェッカー（起動前）

PVEホストで、展開したプロジェクトのディレクトリから実行。150は実際のCT IDに変更する。

```bash
pct config 150 --current 1
python3 proxmox/check.py 150
```

付属チェッカーは読み取り専用。専用CTの保守的な設定例との一致を確認する。異なる正当なルールでもFAILになる。エラーを無視したり、稼働中の他ゲストのルールを変更して通過させたりしない。

使用中のFWバックエンドをNode → Firewall → Optionsで確認し、該当する方の公式コマンドを使う。診断目的でバックエンドの切替やFWサービスの再起動をしない。

iptables（従来型）:

```bash
pve-firewall status
pve-firewall compile
```

nftables型（この機能を有効にしている場合）:

```bash
systemctl is-active proxmox-firewall
/usr/libexec/proxmox/proxmox-firewall compile
```

対象ノードで該当サービスが稼働し、コンパイルにエラーがないことを確認する。パスやコマンドはPVEのバージョン差がありうるため、未導入の場合は該当バージョンの公式ドキュメントを確認。PASSやコンパイル成功だけでは実際の遮断を保証しない。

### 3.3 実通信試験（ゲーム起動後、公開前）

1. CT内からRCON TCP 1234の待受が実際にあることを確認する（ゲーム起動・登録後）。以下はTCP接続だけの確認で、RCON認証やコマンドの試験ではない。アプリの管理操作も別途確認する。

   ```bash
   pct exec 150 -- python3 -c 'import socket; s=socket.create_connection(("127.0.0.1",1234),3); s.close(); print("RCON TCP reachable inside CT")'
   ```

2. 別LAN端末からCTの実IPv4へ試す。`CT_IP` を置換する。接続成功なら公開を中止し、FWを修正。失敗（timeout/refused）は内部待受が確認でき、対象IPへの経路が正しい場合にのみ遮断の証拠となる。有効なIPv6アドレスがあればそちらでも確認する。

   ```bash
   nc -vz -w 3 CT_IP 1234
   # Nmapを利用する場合（別LAN端末）
   nmap -sT -Pn -p 1234 CT_IP
   # IPv6がある場合（実際のアドレスに置換）
   nmap -6 -sT -Pn -p 1234 CT_IPV6
   ```

   RCONは open であってはならない。対象のCTが稼働し正しいIPであること、IPv4/IPv6の経路があることも確認する。LAN内だけの検査でWANの全経路を保証しない。
3. 公開モードではルーターでゲーム用 UDP 7777 のみCTのIPv4へ転送する。ローカルモードでは転送しない（LANからCTのUDP 7777へ直接届くこと、TCP 1234が遮断されることを別LAN端末で確認する）。TCP 1234、PVE管理用8006、SSH、X11はWANへ公開しない。別回線から自分の公開IPv4へのTCP 1234遮断と、UDP 7777への実ゲーム参加・PlayFab登録を確認する（ローカルモードではPlayFab登録確認は不要、LANからのIP直打ち参加のみ確認）。IPv6公開がある場合は同じ検証を行う。UDPスキャンだけで接続成功を判断しない。失敗時はWAN転送を取り消して診断する。
4. すべて確認できた場合だけ通常運用・自動起動へ進む。CT復元、NIC変更、FW変更、PVE更新・移行後には再確認する。

### 3.4 アウトバウンドとネットワーク分離

Output Policy=ACCEPTはSteamCMD、DNS、PlayFab等を阻害しない初期構成。最小権限の送信制御を保証するものではない。CTからPVE管理IP、NAS、他の管理LANへの不要なアクセスは専用VLANや上流ACLで遮断する。同一L2上ではルーターACLだけでは隔離できない場合があるため、実際の経路で検証する。DNS/NTPや必要な外部サービスを誤って遮断しない。IP/ポートの固定ホワイトリストは環境未確定のため自動設定しない。

公式資料: https://github.com/proxmox/pve-docs/blob/master/pve-firewall.adoc

## 4. 初回起動、永続ボリューム、復元

Docker側を正常停止、保存を確認、バックアップを別ストレージにコピー。元CT/VMと新CTが同じPublicIP:7777・ServerGuidで同時に稼働しないようにする。新CTはデータが未設定なので待機モードになる。v0.8は /data が別mountでない場合、またはUID10000でアクセス不可ならゲームを起動しない。PID1がrootなら起動失敗する。PVE設定の問題を特権化で回避しない。

```bash
pct start 150
pct exec 150 -- id
pct exec 150 -- cat /proc/1/status
pct exec 150 -- stat -c '%u:%g %a' /data
# 新規で空の /data に限り、CT内rootとして実行。既存データへ再帰chownしない。
pct exec 150 -- chown 10000:10000 /data
pct exec 150 -- chmod 0700 /data
python3 proxmox/check.py 150 --live
# CT内で実書込み・fsync・削除を試験（既存データに触れない）
pct exec 150 -- setpriv --reuid=10000 --regid=10000 --clear-groups python3 -c 'import os,tempfile; f=tempfile.NamedTemporaryFile(dir="/data"); f.write(b"test"); f.flush(); os.fsync(f.fileno()); f.close()'
# 明示的に待機状態を維持し、次の起動で勝手にゲーム開始させない
pct exec 150 -- setpriv --reuid=10000 --regid=10000 --clear-groups touch /data/maintenance
```

`pct exec` がrootでない/権限不足ならそこで中断し、PVEのサポートする管理経路を確認。host側のUIDは標準マッピングなら110000だが、ストレージ・idmap次第。ホストで固定UIDを仮定したchownはしない。再起動後もowner/modeと実書込みを再検証する。バックアップアーカイブをrootのみがアクセスできるPVE側の一時場所から転送：

```bash
pct push 150 /path/to/confirmed-stop.tar.gz /tmp/astro-restore.tar.gz --perms 0600
pct exec 150 -- chown 10000:10000 /tmp/astro-restore.tar.gz
pct exec 150 -- setpriv --reuid=10000 --regid=10000 --clear-groups /usr/local/bin/astro-local restore /tmp/astro-restore.tar.gz
# 復元成功時のみ一時アーカイブ削除。元バックアップは別場所に保持。
pct exec 150 -- rm /tmp/astro-restore.tar.gz
pct exec 150 -- setpriv --reuid=10000 --regid=10000 --clear-groups /usr/local/bin/astro-local doctor
# ゲーム取得は明示的に行い、完了確認してから起動へ進む
pct exec 150 -- setpriv --reuid=10000 --regid=10000 --clear-groups /usr/local/bin/astro-local update
```

### 4.1 既存データをCTに置いて直接始める（Dockerを経由しない）

移行元の `.savegame` と `AstroServerSettings.ini` をPVEホストに置き、CTへ送って取り込む。何をコピーするかはREADMEの「既存データからの移行」の表と同じ（`Engine.ini` とログは送らない）。上の手順で /data の所有者と書込み試験まで終えてから行う。CTは起動したまま（/data が空なので待機モード）。`pct push` は起動中のCTにだけ送れる。

```bash
A="setpriv --reuid=10000 --regid=10000 --clear-groups /usr/local/bin/astro-local"
# 作業中に再起動しても勝手にゲームを始めないようにする
pct exec 150 -- setpriv --reuid=10000 --regid=10000 --clear-groups touch /data/maintenance
# 受け取り場所（UID 10000、0700）
pct exec 150 -- setpriv --reuid=10000 --regid=10000 --clear-groups install -d -m 0700 /data/import
# PVEホストの移行元ファイルを1つずつ送る（/root/astro-old は例。$ を含む名前は引用符で囲む）
for f in /root/astro-old/*.savegame /root/astro-old/AstroServerSettings.ini; do
  pct push 150 "$f" "/data/import/$(basename "$f")" --user 10000 --group 10000 --perms 0600
done
pct exec 150 -- ls -l /data/import
# 取り込み。ワールド名と次に打つ configure が表示される
pct exec 150 -- $A import /data/import
pct exec 150 -- $A configure --public-ip '実際のグローバルIPv4' --owner '自分のSteam名' --name 'ASTRONEER-3' --save '表示されたワールド名'
# LAN内のみ（ローカルモード）なら代わりにCT自身のLAN IPv4を指定し、ルーターのポート転送はしない:
# pct exec 150 -- $A configure --local --public-ip '192.168.10.50' --owner '自分のSteam名' --name 'ASTRONEER-3' --save '表示されたワールド名'
# 動的グローバルIP回線なら公開モードのまま --ddns を付ける（v0.20、README §4「動的グローバルIP追従（DDNS）」）。
# PlayFab登録はグローバルIP、参加はLAN IPv4:7777直打ちでよい:
# pct exec 150 -- $A configure --public-ip '今のグローバルIPv4' --owner '自分のSteam名' --name 'ASTRONEER-3' --save '表示されたワールド名' --ddns
pct exec 150 -- $A doctor
pct exec 150 -- $A update
pct exec 150 -- $A password
```

`import` は送られた中から `名前$YYYY.MM.DD-hh.mm.ss.savegame` 形式のファイルと `AstroServerSettings.ini`（1つだけ）を探し、`/data/game/Astro/Saved` に権限0600でコピーする。フォルダ構成ごと送った場合も中を探す。リンクはたどらない。SaveGamesに既にワールドがある、または設定ファイルが既にある /data には取り込まない（新しい /data 専用）。INIの `ActiveSaveFileDescriptiveName` が送ったワールドにあればその名前、なければいちばん新しいファイルの名前を表示する。`configure` が残す値と作り直す値はREADMEのとおり（`ServerGuid`、プレイヤーの区分は残り、短いパスワードは作り直す）。

`pct push` はCTの名前空間に入ってからファイルを作るので、`--user 10000 --group 10000` はCT内のUID/GIDとして数値のまま効き、既にある宛先には書かない（pve-containerのソース `src/PVE/CLI/pct.pm` で確認。実機では未試験）。`ls -l` の所有者が `10000`（または `astro`）、権限が `-rw-------` でなければ、取り込む前に `pct exec 150 -- chown 10000:10000 '/data/import/ファイル名'` と `chmod 0600` で直す。PVEホスト側からボリュームを直接開いて（`pct mount` 等）書き込むことはしない（ホスト側のUIDはidmapで変わるため、所有者を誤りやすい）。

取り込みと更新が終わったら、§5の手順で `maintenance` を消して起動する。起動後は次で確認する。

```bash
pct exec 150 -- $A console info
pct exec 150 -- $A console savegame list
pct exec 150 -- $A console player get '移行元で登録していたプレイヤー名'
```

ゲーム内で建物・アイテム・各プレイヤーの進行を確かめたら、§5のメンテナンス手順で待機状態にして `backup` を取り、`pct exec 150 -- setpriv --reuid=10000 --regid=10000 --clear-groups rm -r /data/import` で受け取り場所を消す（`doctor` は残っていると知らせる）。PVEホストの移行元ファイルは消さない。

`pct exec` はPID1のOCI ENVを継承しない。v0.8のastro-local wrapperはASTRO_DATA=/data、STEAMCMD=/data/steamcmd/steamcmd.sh、HOME/WINEPREFIX/WINEDEBUG/WINEDLLOVERRIDES/LANGなどを明示設定する。アーカイブに含まれないWine prefix・SteamCMD・ゲーム本体は再取得する。復元失敗なら停止し、ログを確認する。v0.7以降は不正な設定の検出を公開前に移し、通常のI/O例外では巻き戻すが、ホスト電源断を含む完全なトランザクションではない。残留ファイルを機械的に消さず、別の新規CTで再試行する。

## 5. 停止・運用・更新

updateコマンドが終了コード0で完了し失敗マーカーがないことを確認。v0.8では明示更新もXvfbと停止監督を通り、子プロセスの終了コードだけでは成功と判定しない。登録または正常停止を確認できなかった起動は非ゼロ終了とする（意図した起動途中の停止も含む）。待機モードのまま更新を終え、次回起動を許可するタイミングを管理する。以下は初回起動の直前に実行（新CTのゲームを起動してよいことを確認済み）：

```bash
pct exec 150 -- setpriv --reuid=10000 --regid=10000 --clear-groups rm /data/maintenance
pct shutdown 150 --timeout 300 --forceStop 0
pct status 150
pct start 150
pct console 150
```

各コマンド成功を確認して次へ進む。`pct console` はアプリのコンソールでありOSログイン画面ではない。離脱はPVEコンソールのescape（通常Ctrl+A→Q、表示に従う）。Ctrl+Cは停止要求となりうる。ゲームの実待受・PlayFab登録・外部とLANからの3人接続を確認。外部接続確認にはルーターのUDP転送先切替が必要。旧環境は停止し、設定を復旧できるよう残す。

DDNS有効時は `pct exec 150 -- $A doctor` で設定IPと取得IPの差分、`pct exec 150 -- $A ddns check` で即時比較ができる。Cloudflare連携を使う場合は `/data/ddns.toml` の `[cloudflare]` とトークンファイル（UID10000・0600）をCT内に置く。トークンはバックアップに含まれない。

メンテナンス時はUID10000で`touch /data/maintenance`、正常shutdown（`--timeout 300 --forceStop 0`）、停止確認、再起動して待機。`astro-local doctor` と `backup` を実行。更新前は確認済みバックアップを別ストレージにコピー。update中にPVE shutdown/vzdumpを同時実行しない（pct execで実行した更新はPID1とは別で、PID1のシグナル処理の保証対象外）。更新が失敗したらmaintenanceを残す。updateが完了したときだけ明示的に再起動。日常の強制StopやRebootボタンを正常停止の代わりに使わない。OS再起動の前は手動の正常停止を優先する。`onboot`はすべての受入試験後だけ有効化。

## 6. vzdump/PBS・別CT復元の試験

ゲーム側の`confirmed-stop`は保存ファイル変化＋正常終了の観測に過ぎず、完全性の保証ではない。PVE側で stopped と出ることも同様。通常のゲームセーブ、停止後のアプリバックアップ、PVE全体バックアップの三つを分ける。vzdumpはrootfsとbackup=1のPVE管理mp0を対象にする。bind/deviceは対象外。Snapshotはゲームのアプリ整合性までは保証しないので、初回は手動でゲームを正常停止し、ゲーム保存の確認後に停止済みCTのバックアップを実施する。実際に別CT IDへ復元し、復元されたmp0・容量・UID/GID・world-policy・ServerGuid・バックアップ収録範囲・停止シグナル・firewall・自動起動を確認。復元CTはNIC切断または検証用隔離ネットワーク、onboot=0のまま。旧サーバーと同じID/公開IPで同時起動しない。旧版へロールバックするなら同一ゲームバージョンも含むCTバックアップが必要（アプリバックアップはゲーム本体を含まない）。

PBS/NASをバックアップの保存先にすることと、ゲームの実行データをNAS bind mountすることは別。保持容量は7世代×アーカイブ種類などを実測して決める。rootfs/mp0を別々にロールバックしない。

## 7. 受入試験（PVE実機で必須）

| ID | 試験 | 期待する結果 |
|---|---|---|
| PVE-01 | OCI archive取り込みとCT作成 | 設定が引き継がれ、非rootで起動 |
| PVE-02 | /dataの初回所有権・mount不足 | ゲームが起動せず修復可能 |
| PVE-03 | /dataの実書込み・再起動 | UID/GID・権限・データ維持 |
| PVE-04 | ホスト管理ネットワーク | DNS、経路、外部PlayFab、実ゲームUDP |
| PVE-05 | RCON遮断 | CT内では動く、LAN/WANからTCP1234不可（IPv4/IPv6） |
| PVE-06 | 待機中のshutdown | SIGTERMで正常終了 |
| PVE-07 | プレイ中shutdown | セーブ変化、正常終了、再起動で3人の進行維持 |
| PVE-08 | ホスト計画再起動 | 停止タイムアウト、起動順、保存確認 |
| PVE-09 | 正常停止済みCTのvzdump/PBSと別ID復元 | mp0含むデータと設定・権限が維持 |
| PVE-10 | 新OCIへの更新/旧版ロールバック | 旧CT保存、二重登録なし、ゲーム内整合性 |
| PVE-11 | OOM・ディスク不足・通信切断 | 失敗検知、データ保護、無限再起動なし |
| PVE-12 | ライブ移行/HA | 本版では対象外。必要なら別途試験 |
| PVE-13 | §4.1の直接取り込み（pct push と import） | 所有者10000・0600で届き、ServerGuidと区分が残り、起動・正常停止できる |

Docker・Podman・GitHub Actionsで作ったアーカイブは中身が完全には同じではない（README §1.1）ので、PVE-01以降は実際に使うアーカイブで行う。`check.py`はPVE-01/02/03/05/08の一部を確認するだけ。実機でPASSした項目はまだない。

## 8. 根拠

- PVE公式ドキュメントソース: https://github.com/proxmox/pve-docs/blob/master/pct.adoc
- PVEパッケージ変更履歴（6.0.20、6.1.0、6.1.1、後続セキュリティ修正）: https://github.com/proxmox/pve-container/blob/master/debian/changelog
- 2026-11-04 開発者のOCI E2Eテスト提案（採用済みと断定しない）: https://lore.proxmox.com/pve-devel/20261104190345.2573464-20-m.koeppl%40proxmox.com/
- pctコマンド仕様: https://github.com/proxmox/pve-docs/blob/master/generated/pct.1-synopsis.adoc
- `pct push` の実装（起動中のCTのみ、名前空間内で作成、数値UID/GID）: https://github.com/proxmox/pve-container/blob/master/src/PVE/CLI/pct.pm
- Firewall: https://github.com/proxmox/pve-docs/blob/master/pve-firewall.adoc
- Backup: https://github.com/proxmox/pve-docs/blob/master/vzdump.adoc
- ホスト停止: https://github.com/proxmox/pve-docs/blob/master/pvenode.adoc
- マウント障害報告: https://forum.proxmox.com/threads/proxmox-9-1-5-breaks-lxc-mount-points.180161/ および https://forum.proxmox.com/threads/mountpoints-for-lxc-containers-broken-after-update.180267/


## 追加：v0.10のセキュリティチェック

公式 `pct.conf` の低レベルLXC設定は `:` と `=` の双方で記述できる。`check.py` はそれらを区別せず確認し、専用CTで不要なraw LXC override、hookscript、重複設定、予期しないOCI runtime環境変数を拒否する。OCI変換が生成する複数の `lxc.environment.runtime` 行は許容する。実機の出力表現やベースイメージ変更でチェックが失敗した場合、無条件で解除せず `pct config --current 1` と公式仕様を照合する。

実CT稼働後、正式監査ツールが入ったPVEホスト上で（実際のバックエンドを選ぶ。共有設定は変更しない）:

```sh
python3 audit/official_audit.py pve --project . --out ../audit-pve-v14 --ctid 150 --backend iptables --live
# nftablesバックエンドの場合は --backend nftables
```

FWの実効性はLAN・必要に応じIPv6・外部ネットワークからの接続で確認する。設定・compileの成功をRCON遮断の証明にしない。詳細は3節。
