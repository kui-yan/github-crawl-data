#!/usr/bin/env bash
# ============================================================
# 爬虫数据定时备份到 GitHub 仓库
#
# 用法：
#   1. 把本文件放在仓库目录 /root/github-crawl-data/ 下
#      （爬虫也在该目录里运行，CSV 与断点文件天然在仓库内）
#   2. 手动测试：bash backup_to_github.sh
#   3. 加入定时任务（每 6 小时自动备份一次）：
#      (crontab -l 2>/dev/null; echo '0 */6 * * * bash /root/github-crawl-data/backup_to_github.sh >> /root/backup.log 2>&1') | crontab -
#
# 原理：
#   GitHub 拒绝超过 100MB 的单文件，所以把大 CSV 切成 60MB 分块再提交。
#   CSV 只追加不修改，除最后一块外内容恒定不变，git 不会重复存储，仓库体积可控。
#
# 恢复方法（换新服务器 / 数据丢了的时候）：
#   git clone https://<TOKEN>@github.com/<用户名>/github-crawl-data.git
#   cd github-crawl-data
#   cat backup_parts/data_part_* > "github近30天非fork仓库.csv"     # 拼回完整 CSV
#   nohup python3 github_month_repos_crawler.py --token <TOKEN> > crawl.log 2>&1 &
#   （脚本会校验断点文件里的字节偏移、回滚多余尾部并自动续爬）
# ============================================================
set -e
cd "$(dirname "$0")"

CSV="github近30天非fork仓库.csv"   # 爬虫输出文件名（若用 --out/--days 改了名字，这里同步改）

# 1) 把当前大 CSV 切成 60MB 分块
if [ -f "$CSV" ]; then
    rm -rf backup_parts
    mkdir -p backup_parts
    split -b 60M -d -a 3 "$CSV" backup_parts/data_part_
fi

# 2) 提交（有变化才提交）
git add -A
if ! git diff --cached --quiet; then
    git commit -m "backup: $(date '+%F %T')"
fi

# 3) 推送（失败不中断，下个周期会带上未推送的提交一起重试）
if git push origin HEAD 2>/dev/null; then
    echo "[backup] $(date '+%F %T') 已推送，.git 大小：$(du -sh .git | cut -f1)"
else
    echo "[backup] $(date '+%F %T') 推送失败（网络抖动），下个周期自动重试"
fi
# 注：部分内容可能由AI生成
