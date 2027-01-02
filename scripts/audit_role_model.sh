#!/usr/bin/env bash
# 角色模型重规划审计探针（对应 docs/design/2027-01-02-role-model-redesign.md）
#
# 用法：
#   bash scripts/audit_role_model.sh                      # 审计父仓库挂载的 api-server 子模块
#   bash scripts/audit_role_model.sh <api-server 目录>     # 审计指定目录（例如worktree）
#
# 输出若干 KEY=VALUE 行，便于粘贴进验证证据。只读，不修改任何文件。

set -uo pipefail

API_DIR="${1:-$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)/todo-for-ai-api-server}"

if [ ! -d "$API_DIR" ]; then
    echo "API_DIR_MISSING=$API_DIR"
    exit 1
fi

count_fallback() {
    # 统计 api/ services/ 下仍在手写 owner_id or creator_user_id 的处数（排除权威定义自身）
    ( cd "$API_DIR" && grep -rn --include=*.py "owner_id or .*creator_user_id" api/ services/ \
        | grep -v "effective_owner_user_id" | wc -l )
}

count_org_role_literal() {
    # 组织侧新建成员时直接写枚举的处数
    ( cd "$API_DIR" && grep -rn --include=*.py "role=OrganizationRole\\.\(MEMBER\|VIEWER\|ADMIN\)" api/organizations/ | wc -l )
}

count_naked_owner_check() {
    # 项目判权直接比较 project.owner_id 的处数（应为 0，全部走 services/project_access.py）
    ( cd "$API_DIR" && grep -rn --include=*.py "project.owner_id ==" api/ | wc -l )
}

has_effective_owner_method() {
    ( cd "$API_DIR" && grep -q "def effective_owner_user_id" models/agent.py && echo 1 || echo 0 )
}

echo "API_DIR=$API_DIR"
echo "AGENT_EFFECTIVE_OWNER_METHOD=$(has_effective_owner_method)"
echo "FALLBACK_EXPR_SITES=$(count_fallback)"
echo "ORG_ROLE_ENUM_WRITES=$(count_org_role_literal)"
echo "NAKED_PROJECT_OWNER_CHECKS=$(count_naked_owner_check)"
