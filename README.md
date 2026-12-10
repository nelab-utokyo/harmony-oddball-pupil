# kuriaki の聴覚オドボール実験

Windows上でNI DAQから音を提示し、行動カメラの映像とカメラマイクを連続録画する。瞳孔AVIとフレーム時刻CSVは従来の別系統で収録し、終了後にセッションIDを対応づける。取得・同期には Python、NI-DAQmx、FFmpeg／FFprobe を使う。

## 準備と設定

NI-DAQmxドライバを導入し、`ffmpeg`、`ffprobe`、ライブ表示用の `ffplay` をPATHに通す。このディレクトリで PowerShell を開き、`uv sync` を実行する。提示時間やブロック数、DAQ、カメラ、出力電圧は `experiment.yaml` に設定する。別の設定ファイルを使う場合は `--config <YAML>` を指定する。行動カメラとマイクの機器名は `ffmpeg -hide_banner -list_devices true -f dshow -i dummy` で確認できる。

## 校正なしのパイロット

`experiment.yaml` の `pilot.amplitude_multiplier` で刺激音8種の振幅を一律に調整する。項目を省略すると `1.0`（等倍）になる。`pilot.peak_v: 0.05` で倍率を `2.0` にすると、8音のうち最大のDAQ出力は **0.10 Vpeak** になる。`pilot.peak_v` と倍率の積が 10 Vpeak を超える設定はエラーになる。同期クリックの電圧は `pilot.sync_peak_v` に0より大きく `pilot.peak_v` 以下の値を指定でき、`null` の場合は倍率を掛ける前の `pilot.peak_v` を使う。

```powershell
uv run kuriaki check --pilot
uv run kuriaki preview --pilot
uv run kuriaki run --pilot --rat-id PILOT001
```

`check` は機器なしで倍率適用後のピーク電圧と抽選結果を確認する。`preview` は録画と同期のあと、8音を1回ずつ提示する。`run` はYAMLの馴化・ブロック設定で実験全体を行う。行動録画と照明点滅の確認手順は下の収録手順と共通。パイロットの記録は `output/pilots/` の下に保存し、`pilot_output.json` に振幅倍率、共通ゲイン、WAVごとのピーク電圧を残す。

## 実測校正を使う収録

1. 同梱の `stimuli/stim_list.csv` の `class` 列で刺激音を分類する。実験ブロックの抽選対象は協和音（`con`）4種と不協和音（`dis`）3種。オクターブ音（`oct`）も含む8音を校正とプレビューに使う。YAMLの `calibrated` に目標SPL、ピーク電圧上限、同期クリックの電圧を入力する。
2. 校正済み測定マイクを耳位置に置き、`calibrate` を実行する。入力したゲインで各WAVの100 ms音を1秒間隔で3回提示する。無音を除く100 ms区間の実測RMS SPLを入力する。目標との差が±0.5 dB以内になるまで同じ音を測り直し、8音がそろったらJSONを保存する。測定系とスピーカー・音量設定を変更したときは再校正する。

```powershell
uv run kuriaki calibrate
uv run kuriaki check
```

`check` は実機を使わずに、一覧の8音のWAV形式・ハッシュ、出力電圧、校正との一致を確認し、試行数、公称時間、各ブロックで選んだWAVを表示する。同じYAML、刺激一覧、`--seed` を使うと、`run` でその提示計画を実行できる。

## 収録

先に瞳孔カメラを録画状態にする。同期クリックのピーク電圧は、行動マイクに明瞭に記録できる値を事前の試験で決める。本収録は対話可能なWindowsターミナルから起動する。

```powershell
uv run kuriaki run --rat-id RAT001
```

1. 表示されたセッションIDを瞳孔撮影の記録にも残す。行動カメラの録画開始時に、FFplayのライブ表示ウィンドウが開く。行動録画が安定すると、マイクに同期クリック7回を記録する。
2. プロンプトに従い、両カメラに映る追加照明を3回ON/OFFする。照明が元の状態に戻ったらターミナルに戻り、Enter を押す。Escはこの確認中のキャンセルに使える。実験中はターミナルの Ctrl+C で停止できる。
3. 既定のYAMLでは、無音の馴化300秒の後に5ブロックを提示する。ブロックごとに標準刺激のカテゴリを協和音・不協和音から等確率で選び、そのカテゴリから異なる3音を無作為に抽選する。逸脱刺激は反対のカテゴリから1音を無作為に選ぶ。標準刺激は各30回、逸脱刺激は10回提示する。ブロック間で組み合わせが偶然一致することもある。音は100 ms、音後の無音は1.65秒。各ブロックの前後は5秒ずつ無音、ブロック間休止は4回で各60秒。馴化開始から終了までの公称時間は1,465秒。
4. プログラムが行動MKVを確定して終了したら、瞳孔カメラを止めてAVIとフレーム時刻CSVを保存する。

ライブ表示とMKV録画は同じ行動カメラ入力を使う。表示ウィンドウを閉じたあとも録画は続く。`preview` と `run` の両方で表示が開き、`experiment.yaml` の `camera.live_preview: false` でオフにできる。FFplayを起動できない場合は、ターミナルに通知して録画を続ける。

USB-6361のオンボードクロックでは、192 kHzの要求に対して約191,938.58 Hzが設定される。サンプル数は固定し、`events.csv` の時刻換算にはDAQが返したレートを使う。この機材での馴化開始から終了までの見込みは約1,465.47秒。`mono_ns` はDAQ開始呼び出しとサンプル位置からの推定時刻で、`start_span_ns` は開始呼び出しの幅を示す。

`output/<session-id>/` に行動MKV、`events.csv`、`session.json`、`trial_plan.csv`、`calibration.json` とFFmpegログが残る。プログラムは収録中に映像フレーム数とファイルの進行を監視し、終了時に映像・音声ストリームを検査する。`session.json` の `block_stimuli` に全ブロックの割り当てを、予定表と `events.csv` に試行ごとのWAV名を記録する。予定表はDAQに送る全試行を表し、イベントは開始・終了をDAQで確認できた区間を表す。`sync` と `experiment` のサンプル位置はそれぞれ0から始まる。既定では各セッションに新しいシードを発行する。

## 瞳孔データを時刻で合わせる

行動MKVと瞳孔AVIで、照明が点いた最初のフレームを3回分それぞれ控える。フレーム番号は両方とも0始まり。瞳孔フレーム時刻CSVは `frame,time_s` の2列に整形し、時刻は秒単位で元のフレーム番号に対応させる。別途抽出した瞳孔径は任意で `frame,diameter` のCSVを渡せる。瞳孔径の単位は入力のまま保存する。

```powershell
$session = Read-Host 'output 内のセッションID'
$behaviorFrames = (Read-Host '行動動画の点灯フレーム3つを空白区切りで入力') -split '\s+'
$pupilFrames = (Read-Host '瞳孔動画の点灯フレーム3つを空白区切りで入力') -split '\s+'
uv run kuriaki align --session "output/$session" --pupil-video pupil.avi --pupil-times pupil_frames.csv --behavior-light-frames @behaviorFrames --pupil-light-frames @pupilFrames --diameter pupil_diameter.csv
```

同期クリック列をマイク音から検出し、照明の3組から瞳孔時刻と行動動画時刻のオフセットを求める。結果は `alignment/pupil_frame_map.csv` と `alignment/alignment.json` に保存する。瞳孔径CSVを渡すと、音の開始を0秒とする `pupil_trial_samples.csv` を出力する。集計対象はDAQで終了を確認した試行の音と直後の無音で、ブロック間休止は含めない。照明同期は冒頭の時刻オフセットを推定するため、長時間記録では冒頭・中盤・終盤の録音と刺激ログの対応も通し試験で確認する。

## 検証

```powershell
uv run python -m unittest discover -s tests -v
```

初回の実験前に、`preview` で同期後に校正済みの候補8音を1回ずつ、約14秒かけて提示する。実測校正済みの音が行動動画の音声に入り、3回の照明点滅が両動画に映ることを確認する。試験記録は `output/previews/` に保存する。

```powershell
uv run kuriaki preview
```

通し試験で全500音と両動画が対応すること、途中停止時にも回収したMKVとCSVを開けることを確認する。
