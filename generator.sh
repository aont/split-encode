FONTFILE="c\\\\:/Windows/Fonts/yumin.ttf"
# FONTFILE=/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf

ffmpeg -f lavfi -i testsrc=duration=$((60*60)):size=320x180:rate=30 \
 -vf "drawtext=fontfile=${FONTFILE}:text='%{n}':\
 x=10:y=10:fontsize=96:fontcolor=white:box=1:boxcolor=0x00000099" \
 -c:v libx264 -pix_fmt yuv420p -preset veryfast -crf 23 out.mp4

