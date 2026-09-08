# S3 Observatory — Small Telescope Supernova Survey Observatory

Seestarを自動導入・自動撮影し、差分検出から候補レビュー、報告書生成までを一元化するローカルファーストの観測管制アプリです。

> **重要:** 本ソフトウェアのスコアは「発見」や天体種別を確定しません。TNS/CBAT等への報告は、必ず経験ある観測者が画像・既知天体・人工衛星・小惑星・再観測結果を確認してから行ってください。

## すぐ試す

Python 3.11以降だけで動きます。

```bash
python3 -m s3obs
```

ブラウザで http://127.0.0.1:8787 を開き、観測条件を入力して「観測を開始」を押してください。

画面では対象名、J2000座標（RA/Dec、度）、露出秒数、撮影枚数を指定できます。入力値はサーバー側でも検証され、実機モードでは同じ値がSeestar ALPへ渡されます。

テスト:

```bash
python3 -m unittest discover -s tests -v
```

## 実機接続

1. [Seestar ALP](https://github.com/smart-underworld/seestar_alp) を別プロセス/端末で起動する
2. 環境変数を設定する

```bash
export S3OBS_MODE=alp
export SEESTAR_ALP_URL=http://seestar-alp.local:5555
export SEESTAR_ALP_DEVICE=auto
export SEESTAR_ALP_IMAGE_BASE=http://seestar-alp.local:7556
export SEESTAR_DEVICE_URL=http://192.168.11.119
python3 -m s3obs
```

管制画面はALP/Seestarの接続状態とライブ画像を表示します。導入にはALPの
`goto_target`、撮影開始には`start_stack`アクションを使います。露出間隔は現在、
ALP/Seestar側のスタック設定が適用され、S3 Observatoryの露出秒数・枚数は観測記録
として保持されます。`SEESTAR_ALP_DEVICE=auto`ではデバイス1〜4から接続中の機体を
自動検出します。「現在位置でスタック開始」は自動導入せず、Seestarが現在向いている
方向の撮影だけを開始します。デモモードは実機に命令を送りません。

撮影後に「最新FITSを取り込む」を押すと、`SEESTAR_DEVICE_URL`から保存FITSを
`data/captures/`へ取得します。Seestar S30の2160×3840×3 RGB FITSを検証し、
依存ライブラリなしでPNGプレビューを生成して撮影画像アーカイブへ登録します。
アーカイブ内の2枚を選ぶと、FITSのWCSを使って自動位置合わせし、現在画像で
明るくなった箇所を赤、参照画像で明るかった箇所を青にした差分画像を生成します。
差分残差は点像、線状跡、位置合わせ由来の正負ペア、単一画素に分類されます。
3枚未満の現在画像から得た点像は人間レビュー候補へ昇格しません。
点像残差はWCSからJ2000座標へ変換され、同じ参照画像を使った独立FITS間で
8秒角以内に2回以上再現したものだけが「独立撮影での再現候補」になります。
参照画像ですでに検出されている恒星から15秒角以内の残差は候補から除外します。
また、WCS画角が重ならない画像同士は差分処理を開始せず、選択エラーを返します。
解析可能かつ3枚以上をスタックしたFITSは、対象ごとの正式な参照画像として保存できます。
同じ対象名の新しい撮影画像には「正式参照と差分」操作が表示され、参照画像を選び直さずに
保存済みの正式参照との比較を実行できます。
独立撮影で再現した未知点源は、ローカル既知天体との再照合後に限り、画面の操作で
人間レビューへ追加できます。測光値がない状態では「測光未実施」と明示されます。
手動測光値を記録するまでは承認できず、承認済みでも測光値のない候補から報告下書きは
生成されません。入力した値には「手動入力・要検証」の監査表示が付きます。

## 安全インターロック

観測開始前に緊急停止、天候、太陽高度、対象高度、バッテリー、結露余裕を検査します。いずれかが基準外なら観測命令を送らず、監査ログへ理由を記録します。現在は以下の環境変数でセンサー値を与えられます。

```bash
export S3OBS_EMERGENCY_STOP=false
export S3OBS_WEATHER_SAFE=true
export S3OBS_SUN_ALTITUDE=-18
export S3OBS_TARGET_ALTITUDE=45
export S3OBS_BATTERY=100
export S3OBS_DEW_MARGIN=5
```

本番運用では、これらを気象観測装置やALPの実測テレメトリーへ置き換えてください。観測履歴は成功・失敗と終了時刻を含めてSQLiteへ保存されます。

## パイプライン

`予定作成 → 導入 → 撮影 → 校正/位置合わせ → 差分検出 → 既知天体照合 → 再観測 → 人間レビュー → 報告書生成`

- 候補スコア: S/N、形状、複数フレーム再現性、既知天体との距離を合成
- 自動除外: ホットピクセル、線状像、単一フレーム、既知変光星/小惑星相当
- レビュー: 承認・却下・保留、監査ログ付き
- 出力: TNS向け下書きJSON（銀河系外transient）、CBAT向けテキスト（新星候補）、AAVSO Extended相当CSV
- 実送信: 未実装（意図的）。認証情報と提出者資格を確認した専用コネクターを追加してください

## FITS差分解析

`s3obs/imaging.py` に、2次元primary FITS（BITPIX 8/16/32/-32/-64）の読込、BSCALE/BZERO変換、背景・ノイズ・飽和率の評価、参照画像との差分、局所点源抽出を実装しています。候補にはS/N、FWHM、形状に基づくスコアが付与されます。圧縮FITSやmulti-extension FITSは、解析ワーカー側で通常の2次元FITSへ正規化してから渡してください。

複数フレームでは座標許容差内の検出を追跡し、出現率、総移動量、FWHM、伸長率から `persistent_point_source`、`single_frame`、`hot_pixel`、`linear_artifact`、`moving_object` に分類します。レビューへ送られるのは複数フレームで再現した静止点源だけです。

FITSのTAN WCS（CD行列またはCDELT/CROTA）から検出位置をJ2000座標へ変換できます。管制画面の「既知天体カタログ」へ変光星、小惑星、既報transient、既知アーティファクトを登録すると、個別の照合半径を使った大円角距離照合により既知天体を候補から除外します。外部カタログ同期前のローカルキャッシュとして利用できます。

### 外部カタログ同期

管制画面から観測予定座標の周囲15分角をAAVSO VSXとIAU TNSから同期できます。VSXは認証不要です。TNSはBotページで発行された値を起動環境へ設定してください。

```bash
export TNS_API_KEY='...'
export TNS_BOT_ID='...'
export TNS_BOT_NAME='...'
```

認証情報はSQLiteへ保存しません。同期履歴には成功・失敗、件数、時刻のみを記録します。

MPC照合は、公式MPCheckerへ入力する観測時刻・座標・検索半径・限界等級を候補から自動生成します。公式には位置・時刻照合用の公開APIがないため、結果の確認だけはブラウザ上で人が行い、「一致なし」または一致候補名をアプリへ記録します。MPC観測所コードは起動前に設定してください。

```bash
export S3OBS_MPC_OBSERVATORY_CODE=XXX
```

`XXX` は実際の3文字のMPC観測所コードです。仮のコードや地心 `500` を、実観測地点の代用として使わないでください。

データは `data/s3obs.db` に保存されます。観測画像は `data/captures/` を想定しています（デモではメタデータのみ）。

## 本番化チェック

- FITS校正（dark/flat）、WCS plate solve、PSF photometry、ZOGY/HOTPANTS等の実処理をワーカー化
- Gaia / VSX / SIMBAD / MPC / TNSとの座標照合とキャッシュ
- 20–60分後の再観測、別機材・別観測者による追認
- UTC、J2000、JD、測光系、限界等級、非検出画像の保存
- API鍵はOS secret storeに保管し、送信前に二者承認
- 天候・太陽高度・地平線・結露・バッテリー・緊急停止のインターロック

## ライセンス

MIT。Seestar ALP本体は同梱していません。各依存先のライセンスに従ってください。
