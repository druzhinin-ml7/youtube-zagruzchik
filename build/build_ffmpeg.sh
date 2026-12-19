#!/bin/bash
# Собирает минимальные статические ffmpeg + ffprobe (только то, что нужно для MP3) для macOS 11+.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")" && pwd)"
PREFIX="$ROOT/deps"
export MACOSX_DEPLOYMENT_TARGET=11.0
CF="-mmacosx-version-min=11.0 -arch arm64 -O2"
JOBS=$(sysctl -n hw.ncpu)

cd "$ROOT/src"/lame-*
./configure --prefix="$PREFIX" --disable-shared --enable-static --disable-frontend --disable-decoder CFLAGS="$CF"
make -j"$JOBS"
make install

cd "$ROOT/src"/ffmpeg-*
./configure --prefix="$PREFIX" --arch=arm64 --cc=clang \
  --extra-cflags="$CF -I$PREFIX/include" --extra-ldflags="-mmacosx-version-min=11.0 -arch arm64 -L$PREFIX/lib" \
  --disable-everything --disable-autodetect --disable-doc --disable-debug --disable-network \
  --disable-shared --enable-static --disable-ffplay --enable-ffmpeg --enable-ffprobe \
  --enable-libmp3lame \
  --enable-protocol=file,pipe \
  --enable-demuxer=mov,matroska,mp3,aac,ogg,flac,wav,image2,image_jpeg_pipe,image_png_pipe,image_webp_pipe,mjpeg,ffmetadata \
  --enable-muxer=mp3,image2,mjpeg,null,mp4,mov,ipod,matroska,webm,ffmetadata \
  --enable-decoder=aac,aac_latm,opus,vorbis,mp3,mp3float,flac,alac,pcm_s16le,mjpeg,png,webp,h264,hevc,vp8,vp9 \
  --enable-encoder=libmp3lame,mjpeg,png \
  --enable-parser=aac,opus,vorbis,mpegaudio,mjpeg,png,webp,flac,h264,hevc,vp8,vp9,av1 \
  --enable-bsf=mjpeg2jpeg,aac_adtstoasc,vp9_superframe,vp9_superframe_split,h264_mp4toannexb,hevc_mp4toannexb,extract_extradata,av1_frame_merge,av1_frame_split \
  --enable-filter=aresample,aformat,anull,null,format,scale,crop,copy,loudnorm,volume,atrim,asetpts
make -j"$JOBS"
cp ffmpeg ffprobe "$PREFIX/"
strip "$PREFIX/ffmpeg" "$PREFIX/ffprobe"
echo BUILD_OK
