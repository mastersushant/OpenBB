#!/bin/sh
# Apply the advisor-demo overlay to a pristine Workspace terminalpro tree.
#   sh apply.sh <terminalpro dir>
# Pinned to third_party/workspace c373557b4b7ba6620f516085cdf675bb6a21921c:
# the touched files must match PINNED.sha256 exactly and the patch must apply
# with no fuzz, otherwise the image build fails here.
set -eu
here=$(cd "$(dirname "$0")" && pwd)
cd "$1"
if ! sha256sum -c --quiet "$here/PINNED.sha256"; then
  echo "workspace-patches: Workspace sources differ from the pinned submodule" >&2
  echo "workspace-patches: (c373557b4). Rebuild the patch for the new pin." >&2
  exit 1
fi
if [ -e src/advisor ]; then
  echo "workspace-patches: src/advisor already exists upstream; refusing to overlay" >&2
  exit 1
fi
for patch in "$here"/0*.patch; do
  git apply --check "$patch"
  git apply "$patch"
done
cp -R "$here/overlay/src/advisor" src/advisor
grep -q "AdvisorContextHeader dashboardId" src/routes/tab.tsx
grep -q "resolveCrossBackendSource(source, widgetId)" src/lib/utils/createTemplates.ts
grep -q "reusableTemplateDashboard(items as any, templateId, template)" src/lib/utils/createTemplates.ts
grep -q "isImportFileParam(inputParam)" src/components/DraggableCard/FormParamDef.tsx
grep -q "SHOW_SHARED_WITH_ME && (" src/components/LayoutAuth/AuthSidebar.tsx
grep -q "FeedbackButton dashboardId" src/advisor/AdvisorContextHeader.tsx
echo "workspace-patches: advisor overlay applied"
