### Steps for cleanup

1. Recode each video w/ proper closing and amplified audio via dynaudnorm (cmd below is just for dynaudnorm, pls figure out for the proper video closing without re-encoding):

```
ffmpeg -i "videoin.mp4" -c:v copy -c:a aac -b:a 192k -af dynaudnorm=f=10:g=3:m=35 -movflags use_metadata_tags "outfile.mp4"
```

2. Then, concatenate with embedding their time created metadata by extracting the date of the first media filename it concat (it formatted like [name]_[YYMMDD]_[HHMMSS] OR [name]_[YYYYMMDD]_[HHMMSS], also need agent to figure out by themselves).