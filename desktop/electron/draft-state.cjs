// A prompt acknowledgement may arrive after the user has saved a new
// draft. Track revisions in the owning session, never on the IPC payload.
function noteDraftWrite(source, patch) {
  if (source && (Object.hasOwn(patch, "draft") || Object.hasOwn(patch, "draftAttachments") || Object.hasOwn(patch, "draftEditId")))
    source.draftRevision = (source.draftRevision || 0) + 1;
}

function acknowledgedDraft(source, revision, row, params) {
  if (source.draftRevision !== revision || params.preserveDraft) return {};
  return {
    draft: params.replaceMessageId ? row.draftBeforeEdit || "" : "",
    draftAttachments: params.replaceMessageId ? row.draftAttachmentsBeforeEdit || [] : [],
    draftEditId: "", draftBeforeEdit: "", draftAttachmentsBeforeEdit: [],
  };
}

module.exports = { noteDraftWrite, acknowledgedDraft };
