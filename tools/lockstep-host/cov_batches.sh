#!/bin/zsh
# 用法: tools/lockstep-host/cov_batches.sh <批次清单文件> [额外宿主参数...]
# 清单每行: <标签> <种子> <phase> <生成场数> <起始场> <本批场数>（# 开头为注释）
# 逐批串行跑 run.sh（--lockstep --anchor fight），每批结果在 target/lockstep/<标签>/，已有 summary.json 的批跳过（可续跑）。
# 每批前: pgrep -x SlayTheSpire2 有就等；vm_stat 空闲+非活跃 < 3 GB 就等；每批墙钟上限 BATCH_TIMEOUT 秒（默认 1200）。
# 每 10 秒采一次宿主进程 RSS，峰值写进 target/lockstep/<标签>/rss.txt。
set -u
list=$1; shift
ROOT=${0:A:h:h:h}
STS2=$ROOT/target/release/sts2
IGN=$ROOT/tools/lockstep-host/ignore.txt
TO=${BATCH_TIMEOUT:-1200}
freegb() { vm_stat | awk '/page size of/{ps=$8} /Pages free/{f=$3} /Pages inactive/{i=$3} END{gsub(/\./,"",f);gsub(/\./,"",i);printf "%.1f", (f+i)*ps/1073741824}'; }
while read -r tag seed phase gen start cnt; do
  [[ -z "$tag" || "$tag" == \#* ]] && continue
  out=$ROOT/target/lockstep/$tag
  if [[ -f $out/summary.json ]]; then echo "[skip] $tag 已完成"; continue; fi
  while pgrep -x SlayTheSpire2 >/dev/null; do echo "[wait] 有游戏进程，等 30 秒"; sleep 30; done
  while (( $(freegb | cut -d. -f1) < 3 )); do echo "[wait] 空闲+非活跃 $(freegb) GB，等 30 秒"; sleep 30; done
  echo "[run] $tag seed=$seed phase=$phase gen=$gen [$start,+$cnt) free=$(freegb)GB $(date +%T)"
  mkdir -p $out
  timeout $TO $ROOT/tools/lockstep-host/run.sh $tag --lockstep --fights $gen --fight-start $start --fight-count $cnt \
    --seed $seed --phase $phase --max-turns 30 --anchor fight --sts2 $STS2 --ignore-file $IGN --out $out --export-roots $out/roots "$@" > $out/run.txt 2>&1 &
  pid=$!
  peak=0
  while kill -0 $pid 2>/dev/null; do
    r=$(ps -axo rss,command | awk '/OfflineSearchHarness.dll --lockstep/ && !/awk/ {print $1; exit}')
    [[ -n "$r" ]] && (( r > peak )) && peak=$r
    sleep 10
  done
  wait $pid; rc=$?
  echo "peak_rss_kb=$peak" > $out/rss.txt
  echo "[done] $tag rc=$rc peak_rss=$((peak/1024))MB $(date +%T)"; tail -4 $out/run.txt
  if (( rc == 99 )); then echo "[STOP] 存档/目录清单有差异，停下"; exit 99; fi
done < $list
