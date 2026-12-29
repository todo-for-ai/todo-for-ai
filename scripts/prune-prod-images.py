#!/usr/bin/env python3
"""生产（landui-001）镜像清理：每个 repository 只保留「最新一版镜像」的 tag。

由父仓 scripts/deploy-prod.sh 在发布成功后 scp 到服务器临时执行，也可手工跑：

    scp scripts/prune-prod-images.py landui-001:/tmp/prune.py
    ssh landui-001 'python3 /tmp/prune.py'          # 只打印计划
    ssh landui-001 'python3 /tmp/prune.py --apply'  # 真正删除 + 清悬挂层

判定规则（保守优先，宁可不删也不误删）：
  1. 运行中容器引用的 repo:tag / image ID 永不删除；
  2. 同一 repository 按 **image ID** 分组，创建时间最新的那一版 ID 的所有 tag 全部保留
     （latest、版本号、构建号等别名一个不动，避免打破其他项目的 pull/run 习惯）；
  3. 只删除指向「更旧 image ID」的 tag —— 这才是真正占空间的旧版本；
     名为 `latest` 的 tag 永不删除（它是同项目默认拉取引用，删了会打破别人的 docker pull）；
  4. `docker rmi` 失败（共享层 / 仍被引用）只记录 skip，绝不删容器、volume 或 build cache；
  5. 最后 `docker image prune -f` 只清 dangling 层。

退出码：正常 0；若发现运行中容器引用的镜像消失则返回 1（清理误伤告警）。
"""

import subprocess
import sys

APPLY = "--apply" in sys.argv


def sh(cmd):
    return subprocess.run(cmd, capture_output=True, text=True, check=False)


def image_rows():
    out = sh([
        "docker", "images",
        "--format", "{{.ID}}\t{{.Repository}}\t{{.Tag}}\t{{.CreatedAt}}",
    ]).stdout
    rows = []
    for line in out.splitlines():
        parts = line.split("\t")
        if len(parts) != 4:
            continue
        img_id, repo, tag, created = (p.strip() for p in parts)
        if repo == "<none>" or tag == "<none>":
            continue  # dangling 交给 docker image prune
        rows.append({"id": img_id, "repo": repo, "tag": tag, "created": created})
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


def main():
    refs = running_refs()
    prot_ids = running_ids()
    rows = image_rows()
    before_tags = image_count()
    before_df = df_images()

    by_repo = {}
    for r in rows:
        by_repo.setdefault(r["repo"], []).append(r)

    plan = []
    skipped_latest = []
    for repo, items in by_repo.items():
        # 稳定排序：创建时间倒序，同秒时按 ID 作次序键，避免「谁是最新」在两次运行间漂移
        items.sort(key=lambda x: (x["created"], x["id"]), reverse=True)
        newest_id = items[0]["id"][:8]
        # 保留集合：① 运行中容器实际使用的 ID ② 该 repo 最新一版的 ID ③ latest 指向的 ID
        # （三者都留，是因为删 latest 会打破别人的默认 pull，删最新版又违背「只留最新一版」的初衷）
        keep_ids = {r["id"][:8] for r in items} & prot_ids
        keep_ids.add(newest_id)
        for r in items:
            if r["tag"] == "latest":
                keep_ids.add(r["id"][:8])
        keep_refs = {f'{repo}:{r["tag"]}' for r in items} & refs
        for r in items:
            ref = f'{repo}:{r["tag"]}'
            rid = r["id"][:8]
            if rid in keep_ids or ref in keep_refs:
                continue
            if r["tag"] == "latest":
                skipped_latest.append(ref)
                continue
            plan.append((ref, rid, sorted(keep_ids)[0]))

    print(f"镜像 tag 数 {before_tags}，repository {len(by_repo)}，"
          f"运行中容器保护 ref {len(refs)} 个 / image ID {len(prot_ids)} 个")
    print(f"清理前 docker system df：{before_df}")

    if not plan:
        print("无需清理：每个 repository 只剩最新一版镜像 ID")
    if skipped_latest:
        print(f"保留 latest 别名（指向较旧 ID，属该项目的默认拉取引用）：{', '.join(sorted(skipped_latest))}")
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
