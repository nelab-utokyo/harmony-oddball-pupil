# kuriaki の聴覚オドボール実験

Windows上でNI DAQから音を提示し、行動カメラの映像とカメラマイクを連続録画する。瞳孔AVIとフレーム時刻CSVは従来の別系統で収録し、終了後にセッションIDを対応づける。取得・同期には Python、NI-DAQmx、FFmpeg／FFprobe を使う。

## 準備と実測校正

NI-DAQmxドライバを導入し、`ffmpeg` と `ffprobe` をPATHに通す。このディレクトリで PowerShell を開き、`uv sync` を実行する。行動カメラの映像とマイクを間違えないよう、機器名は `ffmpeg -hide_banner -list_devices true -f dshow -i dummy` で確認できる。既定は `Innomaker-U20CAM-1080PD&N-S1` と `Microphone (USB Audio)`。実行時に `--video-device`、`--audio-device`、`--ffmpeg`、`--ffprobe` で変更できる。

1. 同梱の `stimuli/` から標準音3本と逸脱音1本を選ぶ。下のファイル名はコマンド例。目標SPLとピーク電圧上限には装置と実験条件に合う値を入力する。
2. 校正済み測定マイクを耳位置に置き、`calibrate` を実行する。入力したゲインで各WAVの100 ms音を1秒間隔で3回提示する。無音を除く100 ms区間の実測RMS SPLを入力する。目標との差が±0.5 dB以内になるまで同じ音を測り直し、4音がそろったらJSONを保存する。測定系とスピーカー・音量設定を変更したときは再校正する。

```powershell
$stimuli = @('--standard', 'con_M3.wav', 'con_P4.wav', 'con_P5.wav', '--deviant', 'dis_M2.wav')
$target = Read-Host '実験で指定する目標SPL (dB)'
$ceiling = Read-Host '機器で確認したピーク電圧上限 (V)'
uv run kuriaki calibrate @stimuli --target-spl-db $target --max-peak-v $ceiling --output calibration.json
uv run kuriaki check @stimuli --target-spl-db $target --calibration calibration.json
```

`check` は実機を使わずに、WAVの形式・ハッシュ、4音の出力電圧、校正との一致、試行数と公称時間を確認する。DAQの既定チャンネルは `Dev1/ao0`。変更時は `--daq-channel` を校正、検証、本収録のすべてに指定する。

## 収録

先に瞳孔カメラを録画状態にする。同期クリックのピーク電圧は、行動マイクに明瞭に記録できる値を事前の試験で決める。本収録は対話可能なWindowsターミナルから起動する。

```powershell
$syncPeak = Read-Host '事前に確認した同期クリックのピーク電圧 (V)'
uv run kuriaki run @stimuli --target-spl-db $target --calibration calibration.json --rat-id RAT001 --sync-peak-v $syncPeak
```

1. 表示されたセッションIDを瞳孔撮影の記録にも残す。行動録画が安定すると、マイクに同期クリック7回を記録する。
2. プロンプトに従い、両カメラに映る追加照明を3回ON/OFFする。照明が元の状態に戻ったら Enter を押す。Escはこの確認中のキャンセルに使える。実験中は Ctrl+C で停止できる。
3. 無音の馴化300秒の後に、標準音を各30回、逸脱音を10回含むブロックを5回提示する。音は100 ms、音後の無音は1.65秒。各ブロックの前後は5秒ずつ無音、ブロック間休止は4回で各60秒。馴化開始から終了までの公称時間は1,465秒。
4. プログラムが行動MKVを確定して終了したら、瞳孔カメラを止めてAVIとフレーム時刻CSVを保存する。

USB-6361のオンボードクロックでは、192 kHzの要求に対して約191,938.58 Hzが設定される。サンプル数は固定し、`events.csv` の時刻換算にはDAQが返したレートを使う。この機材での馴化開始から終了までの見込みは約1,465.47秒。`mono_ns` はDAQ開始呼び出しとサンプル位置からの推定時刻で、`start_span_ns` は開始呼び出しの幅を示す。

`output/<session-id>/` に行動MKV、`events.csv`、`session.json`、`trial_plan.csv`、`calibration.json` とFFmpegログが残る。プログラムは収録中に映像フレーム数とファイルの進行を監視し、終了時に映像・音声ストリームを検査する。予定表はDAQに送る全試行を表し、`events.csv` は開始・終了をDAQで確認できた区間を表す。`sync` と `experiment` のサンプル位置はそれぞれ0から始まる。既定では各セッションに新しいシードを発行し、再現試験には `--seed` を指定できる。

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

初回の実験前に、`preview` で同期後に校正済みの4音を1回ずつ、約7秒かけて提示する。実測校正済みの音が行動動画の音声に入り、3回の照明点滅が両動画に映ることを確認する。試験記録は `output/previews/` に保存する。

```powershell
uv run kuriaki preview @stimuli --target-spl-db $target --calibration calibration.json --sync-peak-v $syncPeak
```

通し試験で全500音と両動画が対応すること、途中停止時にも回収したMKVとCSVを開けることを確認する。
