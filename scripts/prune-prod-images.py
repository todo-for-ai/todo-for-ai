#!/usr/bin/env python3
"""生产（landui-001）镜像清理：每个 repository 只保留「最新一版镜像」的 tag。

由父仓 scripts/deploy-prod.sh 在发布成功后 scp 到服务器临时执行，也可手工跑：

    scp scripts/prune-prod-images.py landui-001:/tmp/prune.py
    ssh landui-001 'python3 /tmp/prune.py'          # 只打印计划
    ssh landui-001 'python3 /tmp/prune.py --apply'  # 真正删除 + 清悬挂层

判定规则（保守优先，宁可不删也不误删）：

  1. 运行中容器引用的 repo:tag 和 image ID 永不删除；
  2. `latest` tag 永不删除，且它指向的 image ID 上的所有 tag 一并保留
     （不打破其他项目 `docker pull` 的默认引用）；
  3. 「最新一版」按 **tag 名里的版本号** 判定：把 tag 中的数字段取出比较
     （`20261230-001` → (20261230, 1)，`v0.6.17` → (0, 6, 17)），取最大者，
     它的 image ID 上的所有 tag 保留；其余指向更旧 ID 的 tag 才删除；
  4. 一个 repository 的 tag 全都解析不出数字、且没有 latest 时**跳过该 repo**
     （无法判断新旧，不赌）；
  5. 不使用 `docker images` / `image inspect` 的时间戳：实测同一批构建的镜像
     `.Created` 完全相同、ID 也无序，按时间排序会把旧版误当最新版；
  6. `docker rmi` 失败（共享层 / 仍被引用）只记录 skip，绝不删容器、volume、build cache；
     最后只 `docker image prune -f` 清 dangling 层。

退出码：正常 0；若发现运行中容器引用的镜像消失则返回 1（清理误伤告警）。
"""

import re
import subprocess
import sys

APPLY = "--apply" in sys.argv


def sh(cmd):
    return subprocess.run(cmd, capture_output=True, text=True, check=False)


def image_rows():
    out = sh([
        "docker", "images",
        "--format", "{{.ID}}\t{{.Repository}}\t{{.Tag}}",
    ]).stdout
    rows = []
    for line in out.splitlines():
        parts = line.split("\t")
        if len(parts) != 3:
            continue
        img_id, repo, tag = (p.strip() for p in parts)
        if repo == "<none>" or tag == "<none>":
            continue  # dangling 交给 docker image prune
        rows.append({"id": img_id[:8], "repo": repo, "tag": tag})
    return rows


def running_refs():
    out = sh(["docker", "ps", "--format", "{{.Image}}"]).stdout
    return {line.strip() for line in out.splitlines() if line.strip()}


def running_ids():
    """运行中容器实际使用的 image 短 ID（8 位，与 docker images 的 .ID 对齐）。"""
    out = sh(["docker", "ps", "--format", "{{.ID}}"]).stdout.split()
    ids = set()
    if out:
        res = sh(["docker", "inspect", "--format", "{{.Image}}", *out]).stdout.splitlines()
        for line in res:
            if line.strip():
                ids.add(line.strip().replace("sha256:", "")[:8])
    return ids


def image_count():
    return len(sh(["docker", "images", "-q"]).stdout.split())


def df_images():
    for line in sh(["docker", "system", "df"]).stdout.splitlines():
        parts = line.split()
        if parts and parts[0] == "Images":
            return " ".join(parts)
    return "(docker system df 无 Images 行)"


def version_key(tag):
    """tag 里的数字段元组；解析不出数字返回 None（不参与新旧比较）。"""
    nums = re.findall(r"\d+", tag)
    if not nums:
        return None
    return tuple(int(n) for n in nums)


def ids_keys(items):
    """每个 image ID 取它名下 tag 里最大的版本键（无数字 tag 记为 (-1,)）。"""
    ids = {}
    for r in items:
        key = version_key(r["tag"])
        ck = (-1,) if key is None else key
        best = ids.get(r["id"])
        if best is None or ck > best:
            ids[r["id"]] = ck
    return ids


def main():
    refs = running_refs()
    prot_ids = running_ids()
    rows = image_rows()
    before_tags = image_count()
    before_df = df_images()

    # 按短名分组：`agent-email-backend:ci` 与 `ghcr.io/x/agent-email-backend:v0.6.17`
    # 是同一个镜像的两种写法，按全名分组会把它们当成两个仓库而互相看不见。
    by_repo = {}
    for r in rows:
        by_repo.setdefault(r["repo"].split("/")[-1], []).append(r)

    plan = []
    skipped_repos = []
    for repo, items in by_repo.items():
        keys = ids_keys(items)
        keep_ids = {r["id"] for r in items} & prot_ids
        has_latest = any(r["tag"] == "latest" for r in items)

        if all(k == (-1,) for k in keys.values()):
            skipped_repos.append(repo)
            continue  # tags 全无数字版本号：无法判定新旧，整个 repo 不动

        # 最新一版：版本键最大者（并列时按 ID 取大，保证两次运行结果一致）
        newest_id = max(sorted(keys), key=lambda i: (keys[i], i))
        keep_ids.add(newest_id)
        # latest 指向的 ID 上的所有 tag 一并保留
        for r in items:
            if r["tag"] == "latest":
                keep_ids.add(r["id"])

        # tag 的完整名字可能带 registry 前缀（ghcr.io/x/app:tag 与 app:tag），
        # 一律按原始全名拼 ref，短名只用于分组
        keep_refs = {f'{r["repo"]}:{r["tag"]}' for r in items} & refs
        for r in items:
            ref = f'{r["repo"]}:{r["tag"]}'
            if r["id"] in keep_ids or ref in keep_refs:
                continue
            plan.append((ref, r["id"], newest_id))

    print(f"镜像 tag 数 {before_tags}，repository(按短名) {len(by_repo)}，"
          f"运行中容器保护 ref {len(refs)} 个 / image ID {len(prot_ids)} 个")
    print(f"清理前 docker system df：{before_df}")

    if skipped_repos:
        print(f"跳过（tag 无数字版本号，无法判定新旧）：{', '.join(sorted(skipped_repos))}")
    if not plan:
        print("无需清理：每个 repository 只剩最新一版镜像 ID")

    removed = 0
    for ref, old_id, keep_id in sorted(plan):
        if not APPLY:
            print(f"  would-rmi {ref}  (旧 ID {old_id} → 保留 {keep_id})")
            continue
        res = sh(["docker", "rmi", ref])
        if res.returncode == 0:
            removed += 1
            print(f"  removed {ref}  (旧 ID {old_id})")
        else:
            err = (res.stderr or "").strip().splitlines()
            print(f"  skip {ref}：{err[-1] if err else 'rmi failed'}")

    if APPLY:
        sh(["docker", "image", "prune", "-f"])
        print(f"清理后 docker system df：{df_images()}")
        print(f"DONE 镜像 tag 数 {before_tags} → {image_count()}，删除旧版本 tag {removed} 个")

    # 保护校验：运行中容器引用的镜像引用必须仍然存在
    missing = [ref for ref in refs
               if not ref.startswith("sha256:") and len(ref) not in (8, 12, 40, 64)
               and sh(["docker", "image", "inspect", "--format", "{{.Id}}", ref]).returncode != 0]
    if missing:
        print(f"ERROR 运行中容器引用的镜像已消失：{', '.join(missing)}")
        return 1
    print(f"CHECK_OK 运行中容器引用的 {len(refs)} 个镜像引用全部仍在")
    return 0


if __name__ == "__main__":
    sys.exit(main())
