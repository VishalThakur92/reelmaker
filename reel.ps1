# Convenience launcher: .\reel.ps1 .\clips -m track.mp3 -o reel.mp4
param([Parameter(ValueFromRemainingArguments=$true)]$Args)
python -m reelmaker @Args
