# Video split encoding

I investigated how to perform split encoding of a video. The methods described on the pages below work, but they cause slight timestamp drift. The DMM article corrects using the frame rate, which cannot be used with VFR.

* [osx - Is there a way to pause and resume FFmpeg encoding? - Video Production Stack Exchange](https://video.stackexchange.com/questions/17061/is-there-a-way-to-pause-and-resume-ffmpeg-encoding)
* [エンコーダーを支えるffmpeg活用 - DMM inside](https://inside.dmm.com/entry/2020/03/24/evolving_content_delivery_platform_08)

After trial and error, I found that generating `ffconcat` playlists keeps timestamps aligned without a separate correction pass. Each segment retains its duration inside the playlist, so concatenation reproduces the original timing automatically.

## Requirements

* Python 3.8 or later
* ffmpeg / ffprobe
* Python packages: [`tqdm`](https://github.com/tqdm/tqdm) for progress display

## Preparation

### Install required packages

```python
! pip install qrcode pillow tqdm
```

See here for nvencc installation details:
[NVEnc/Install.ja.md at master · rigaya/NVEnc](https://github.com/rigaya/NVEnc/blob/master/Install.ja.md)
On Ubuntu you may need to add the ffmpeg-4 repository depending on the distribution version.
Be careful because the version on Google Colaboratory may change depending on circumstances.

```python
! lsb_release -a
```

```
No LSB modules are available.
Distributor ID:	Ubuntu
Description:	Ubuntu 20.04.5 LTS
Release:	20.04
Codename:	focal
```

```python
! curl -LO https://github.com/rigaya/NVEnc/releases/download/7.13/nvencc_7.13_Ubuntu20.04_amd64.deb
```

```python
! apt update
# ! add-apt-repository -y ppa:jonathonf/ffmpeg-4
! apt install ./nvencc_7.13_Ubuntu20.04_amd64.deb
```

### Generate input video

```python
! rm -rf input_seg_1
```

```python
import qrcode
import PIL
import sys
import subprocess
import os
import shutil
import tqdm
import datetime

video_width = 160
video_height = 120
tz_jst = datetime.timezone(datetime.timedelta(hours=9))

qr = qrcode.QRCode(box_size=1, error_correction=qrcode.constants.ERROR_CORRECT_H)

outfn = "original.mp4"
ffmpeg = subprocess.Popen(("ffmpeg", "-hide_banner", "-y", "-f", "image2pipe", "-c:v", "bmp", "-r", "30000/1001", "-i", "-", "-filter_complex", f"[0]scale=(iw*{video_height})/ih:{video_height}:flags=neighbor[scale]; [scale]pad={video_width}:{video_height}:(ow-iw)/2:(oh-ih)/2:white[v]", "-map", "[v]", "-pix_fmt", "yuv420p", "-c:v", "libx264", "-crf", "20", outfn), stdin=subprocess.PIPE)

for count in tqdm.tqdm(range(30*60*5), ):
    qr.add_data(f"{count}")
    qr.make()
    qr_img = qr.make_image() # .convert('RGB')
    qr_img.save(ffmpeg.stdin, format="bmp")
    qr.clear()

ffmpeg.stdin.close()
ret = ffmpeg.wait()
if ret!=0: raise Exception(f"{ret=}")
```

```
100%|██████████| 9000/9000 [01:01<00:00, 145.46it/s]
```

## Split encoding

* Split into ffconcat segments

```python
! rm -rf original_concat
! mkdir original_concat
! ffmpeg -hide_banner -loglevel warning -i original.mp4 -f segment -c:v copy -segment_time 2 -segment_list_type ffconcat -segment_list original_concat/index.ffconcat -segment_format mpegts -reset_timestamps 1 original_concat/%05d.ts
```

Note: Forcing keyframes before segmenting may still be necessary if the source does not
provide suitable cut points. You can re-encode in advance with something like
`-force_key_frames "expr:gte(t,n_forced*SEG)"` to align keyframes with the chosen segment
length.

* Compute each segment's original timestamp

```python
import shlex

seglist = []
pos = 0.0

with open("original_concat/index.ffconcat", "rt", encoding="utf-8") as fp_concat:
    current = None
    for raw_line in fp_concat:
        line = raw_line.strip()
        if not line or line.startswith("#") or line.startswith(";"):
            continue
        key, _, value = line.partition(" ")
        key = key.strip().lower()
        value = value.strip()
        if key == "ffconcat":
            continue
        if key == "file":
            tokens = shlex.split(value)
            if not tokens:
                continue
            current = tokens[0]
            seglist.append((current, pos))
        elif key == "duration" and current is not None:
            try:
                pos += float(value)
            except ValueError:
                pass

print(seglist)
```

```
[('00000.ts', 0), ('00001.ts', 6.639967), ('00002.ts', 14.381034), ('00003.ts', 21.321301), ('00004.ts', 28.495134), ('00005.ts', 36.302934), ('00006.ts', 43.543501), ('00007.ts', 50.350301), ('00008.ts', 57.490768), ('00009.ts', 65.165101), ('00010.ts', 72.005268), ('00011.ts', 78.578501), ('00012.ts', 85.718968), ('00013.ts', 92.926168), ('00014.ts', 100.233468), ('00015.ts', 107.874435), ('00016.ts', 114.78133500000001), ('00017.ts', 121.32120200000001), ('00018.ts', 128.72860200000002), ('00019.ts', 135.93580200000002), ('00020.ts', 143.743602), ('00021.ts', 150.51703500000002), ('00022.ts', 157.85770200000002), ('00023.ts', 164.89806900000002), ('00024.ts', 172.438936), ('00025.ts', 179.61276900000001), ('00026.ts', 186.119269), ('00027.ts', 192.859336), ('00028.ts', 199.83296900000002), ('00029.ts', 207.17363600000002), ('00030.ts', 214.28073600000002), ('00031.ts', 221.08753600000003), ('00032.ts', 228.06116900000004), ('00033.ts', 234.73450200000005), ('00034.ts', 241.74150200000005), ('00035.ts', 248.98206900000005), ('00036.ts', 256.055802), ('00037.ts', 262.76250200000004), ('00038.ts', 269.50256900000005), ('00039.ts', 276.54293600000005), ('00040.ts', 283.58330300000006), ('00041.ts', 290.62367000000006), ('00042.ts', 297.79750300000006)]
```

* Encode each segment with the encoder of your choice

```python
! rm -rf encoded_concat
! mkdir encoded_concat

import subprocess
import os
import sys
import tqdm

for segfn, pos in tqdm.tqdm(seglist):
    infn = os.path.join("original_concat", segfn)
    if not os.path.exists(infn): break
    outfn = os.path.join("encoded_concat", segfn)
    nvencfn = os.path.join("encoded_concat", f"nvenc.ts")

    subprocess.check_call(("nvencc", "-i", infn, "--qvbr", "30", "-o", nvencfn))
    os.replace(nvencfn, outfn)
```

```
100%|██████████| 43/43 [01:14<00:00,  1.74s/it]
```

* Merge the segments

```python
! cp original_concat/index.ffconcat encoded_concat/index.ffconcat
! ffmpeg -hide_banner -loglevel warning -y -f concat -safe 0 -i encoded_concat/index.ffconcat -c copy encoded.mp4
```

## Notes

`ffconcat` relies on the durations recorded in the playlist, so the merge should line up automatically. You can inspect timestamps with `ffprobe` if you want to confirm the results.

```python
! ffprobe -hide_banner -loglevel warning -i original_concat/00001.ts  -show_frames -select_streams v:0 -print_format json > original_frames.json
! ffprobe -hide_banner -loglevel warning -i encoded_concat/00001.ts  -show_frames  -select_streams v:0 -print_format json > encoded_frames.json
```

```python
! ffprobe -hide_banner -loglevel warning -i original_concat/00001.ts  -show_packets -select_streams v:0 -print_format json > original_packets.json
! ffprobe -hide_banner -loglevel warning -i encoded_concat/00001.ts  -show_packets  -select_streams v:0 -print_format json > encoded_packets.json
```

Check timestamp drift:

```python
import subprocess
import json
import tqdm
import sys

def ffprobe_packets(inputfn):
    ffprobe = subprocess.Popen(("ffprobe", "-hide_banner", "-i", inputfn, "-show_packets", "-select_streams", "v:0", "-print_format", "json",), stdout=subprocess.PIPE)
    probed_data = json.load(ffprobe.stdout)
    ret = ffprobe.wait()
    if ret != 0: raise Exception(f"{ret=}")
    packets = probed_data["packets"]
    for packet_num, packet in enumerate(packets): packet["packet_num"] = packet_num
    return sorted(packets, key=lambda x: x["pts"])

def ffprobe_frames(inputfn):
    ffprobe = subprocess.Popen(("ffprobe", "-hide_banner", "-i", inputfn, "-show_frames", "-select_streams", "v:0", "-print_format", "json",), stdout=subprocess.PIPE)
    probed_data = json.load(ffprobe.stdout)
    ret = ffprobe.wait()
    if ret != 0: raise Exception(f"{ret=}")
    return probed_data["frames"]

sys.stderr.write("info: ffprobe original.mp4\n")
original_frames = ffprobe_frames("original.mp4")

sys.stderr.write("info: ffprobe encoded.mp4\n")
encoded_frames = ffprobe_frames("encoded.mp4")

original_pts_list = []
diff_percentage_list = []
# with open("ts.csv", "wt") as fp_csv:
# fp_csv.write("frame_num,input_pts,encoded_pts,diffts,percentage\n")
for frame_num in tqdm.trange(len(original_frames)):
    
    original_frame = original_frames[frame_num]
    encoded_frame = encoded_frames[frame_num]

    original_pts = float(original_frame["pkt_pts_time"])
    encoded_pts = float(encoded_frame["pkt_pts_time"])
    diffts = encoded_pts - original_pts
    percentage = 100 * diffts / original_pts if original_pts>0 else 0
    # fp_csv.write(f"{frame_num},{original_pts},{encoded_pts},{diffts},{percentage}\n")
    original_pts_list.append(original_pts)
    diff_percentage_list.append(percentage)

%matplotlib inline
import matplotlib.pyplot as plt
plt.plot(original_pts_list, diff_percentage_list)
```

```
info: ffprobe original.mp4
info: ffprobe encoded.mp4
100%|██████████| 9000/9000 [00:00<00:00, 439961.96it/s]
```

OpenCV check of timestamp drift
(Using OpenCV can automatically reset the initial position to 0 or produce odd final timestamps, so it might be better to avoid it.)

```python
import subprocess
import os
import sys
import cv2

video_orig = cv2.VideoCapture("original.mp4")
video_enc = cv2.VideoCapture("encoded.mp4") # argument is file path

frame_count = int(video_enc.get(cv2.CAP_PROP_FRAME_COUNT))

with open("ts_opencv.csv", "wt") as fp_csv:
    fp_csv.write("frame_num,pos_orig,pos_enc,diffts,percentage\n")
    for frame_num in tqdm.tqdm(range(frame_count)):
        ret, frame = video_enc.read()
        pos_enc = video_enc.get(cv2.CAP_PROP_POS_MSEC) * 1e-3

        ret0, frame0 = video_orig.read()
        pos_orig = video_orig.get(cv2.CAP_PROP_POS_MSEC) * 1e-3
        #if i>0:
        diffts = pos_enc-pos_orig
        percentage = 100*diffts/pos_orig if pos_orig>0 else 0
        fp_csv.write(f"{frame_num},{pos_orig},{pos_enc},{diffts},{percentage}\n")
        # sys.stderr.write(f"{percentage=}\n")
```

```
100%|██████████| 9000/9000 [00:03<00:00, 2682.27it/s]
```

Read QR codes to verify frame numbers and confirm that frames are not duplicated:

```python
import subprocess
import os
import sys
import cv2

video = cv2.VideoCapture("encoded.mp4")
frame_count = int(video.get(cv2.CAP_PROP_FRAME_COUNT))


qrd = cv2.QRCodeDetector()

for i in range(frame_count):
    ret, frame = video.read()

    retval, decoded_info, points, straight_qrcode = qrd.detectAndDecodeMulti(frame)
    if not retval:
        sys.stderr.write(f"{i}: qr not detected\n")
        continue

    if len(decoded_info)!=1:
        sys.stderr.write(f"{i}: {len(decoded_info)=}\n")

    dec_inf = decoded_info[0]
    if dec_inf=='':
        sys.stderr.write(f"{i}: qr not detected\n")
        continue

    if dec_inf != f"{i}":
        sys.stderr.write(f"{i}, {dec_inf}\n")
```