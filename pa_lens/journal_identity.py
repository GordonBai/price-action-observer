"""Reviewed journal code migrations that preserve closed-bar observation rules."""

# This allowlist lives outside the hashed rule and ingestion modules so the
# exact target hash can be pinned without referring to itself.
COMPATIBLE_CORE_MIGRATIONS = frozenset({
    (
        "22377505f41ce532bdceb15dc2dd7e7d9efc069402744ff85aab77df6a6aa226",
        "4e133c6b2ab88fa094b0d139a93165b44e1ccfde02bb60825d8eba3fce024059",
    ),
    (
        "917fba517d2cc4d1d34940f8835f033edc39d9fd111ed6ba92fff7e12e4ef8eb",
        "4e133c6b2ab88fa094b0d139a93165b44e1ccfde02bb60825d8eba3fce024059",
    ),
    (
        "22377505f41ce532bdceb15dc2dd7e7d9efc069402744ff85aab77df6a6aa226",
        "f6e1c6306c53af4771c53e4fa671e9ffcb4bc04a4aa82ce4511262637389fe0b",
    ),
    (
        "4e133c6b2ab88fa094b0d139a93165b44e1ccfde02bb60825d8eba3fce024059",
        "f6e1c6306c53af4771c53e4fa671e9ffcb4bc04a4aa82ce4511262637389fe0b",
    ),
    (
        "917fba517d2cc4d1d34940f8835f033edc39d9fd111ed6ba92fff7e12e4ef8eb",
        "f6e1c6306c53af4771c53e4fa671e9ffcb4bc04a4aa82ce4511262637389fe0b",
    ),
    (
        "22377505f41ce532bdceb15dc2dd7e7d9efc069402744ff85aab77df6a6aa226",
        "c9d0abed022bad060eabfa8b1ad062a0fe7800379d9386fdfb8a29eb7964cb41",
    ),
    (
        "4e133c6b2ab88fa094b0d139a93165b44e1ccfde02bb60825d8eba3fce024059",
        "c9d0abed022bad060eabfa8b1ad062a0fe7800379d9386fdfb8a29eb7964cb41",
    ),
    (
        "917fba517d2cc4d1d34940f8835f033edc39d9fd111ed6ba92fff7e12e4ef8eb",
        "c9d0abed022bad060eabfa8b1ad062a0fe7800379d9386fdfb8a29eb7964cb41",
    ),
    (
        "f6e1c6306c53af4771c53e4fa671e9ffcb4bc04a4aa82ce4511262637389fe0b",
        "c9d0abed022bad060eabfa8b1ad062a0fe7800379d9386fdfb8a29eb7964cb41",
    ),
    (
        "22377505f41ce532bdceb15dc2dd7e7d9efc069402744ff85aab77df6a6aa226",
        "1f3c46fcf2546c85576a69e35ec23895cd4a508f9b1cd2ec662b5404cd9d3e5e",
    ),
    (
        "4e133c6b2ab88fa094b0d139a93165b44e1ccfde02bb60825d8eba3fce024059",
        "1f3c46fcf2546c85576a69e35ec23895cd4a508f9b1cd2ec662b5404cd9d3e5e",
    ),
    (
        "917fba517d2cc4d1d34940f8835f033edc39d9fd111ed6ba92fff7e12e4ef8eb",
        "1f3c46fcf2546c85576a69e35ec23895cd4a508f9b1cd2ec662b5404cd9d3e5e",
    ),
    (
        "c9d0abed022bad060eabfa8b1ad062a0fe7800379d9386fdfb8a29eb7964cb41",
        "1f3c46fcf2546c85576a69e35ec23895cd4a508f9b1cd2ec662b5404cd9d3e5e",
    ),
    (
        "f6e1c6306c53af4771c53e4fa671e9ffcb4bc04a4aa82ce4511262637389fe0b",
        "1f3c46fcf2546c85576a69e35ec23895cd4a508f9b1cd2ec662b5404cd9d3e5e",
    ),
})

# This update adds separately archived decision packets. Existing bars,
# evidence envelopes and engine rules retain their meaning.
_DECISION_PACKET_CORE = "89dfe7b6406b2adf7ac2c572e3c6075ced6259c751ee300406e261d014214b17"
COMPATIBLE_CORE_MIGRATIONS |= frozenset(
    (previous, _DECISION_PACKET_CORE)
    for previous in {digest for pair in COMPATIBLE_CORE_MIGRATIONS for digest in pair}
)

# Stricter decision projection and validation preserve the recorded input tape.
_DECISION_FRESHNESS_CORE = "6602d7d5efe09505dbb621e5110a9ebea37732a0b26ef9602443f515c3248d48"
COMPATIBLE_CORE_MIGRATIONS |= frozenset(
    (previous, _DECISION_FRESHNESS_CORE)
    for previous in {digest for pair in COMPATIBLE_CORE_MIGRATIONS for digest in pair}
)

# Refresh the two evaluate() source-file audit hashes after adding the
# dashboard reconstructor. Source claims and audited execution logic are unchanged.
COMPATIBLE_KNOWLEDGE_MIGRATIONS = frozenset({
    ("fa31755537fb7e9bedbd53cf87baa2a7fdb827f331c579410dc3932b3d7d6275",
     "1ef8caeadc30f30e7068effe9dfff062535699af916203f9cd9500ee2d19daec"),
})

# The dashboard adds causal projections over the unchanged closed-bar tape.
_DASHBOARD_REPLAY_CORE = "cd14016083e43774a6214bc7f722996735f6ad40023fcf6638db3be6a9a43e25"
COMPATIBLE_CORE_MIGRATIONS |= frozenset(
    (previous, _DASHBOARD_REPLAY_CORE)
    for previous in {digest for pair in COMPATIBLE_CORE_MIGRATIONS for digest in pair}
)

# Add bar provenance and enforce availability during dashboard replay. The
# original closed-bar tape and the evaluate() rules retain their meaning.
_REPLAY_CUTOFF_CORE = "09044cf749fcfdcf403cbe2f640bb8ce675350963240ac906e0f323425ddef79"
COMPATIBLE_CORE_MIGRATIONS |= frozenset(
    (previous, _REPLAY_CUTOFF_CORE)
    for previous in {digest for pair in COMPATIBLE_CORE_MIGRATIONS for digest in pair}
)
_REPLAY_CUTOFF_KNOWLEDGE = "3e4b8c339a6bcfc9fa39f38c1aea8e9620ef40cb997eb4600a128d2eaa08fc16"
COMPATIBLE_KNOWLEDGE_MIGRATIONS |= frozenset(
    (previous, _REPLAY_CUTOFF_KNOWLEDGE)
    for previous in {digest for pair in COMPATIBLE_KNOWLEDGE_MIGRATIONS for digest in pair}
)

# Market attempts retain retry receipts separately from original evidence.
# The replay audit hash also covers the stricter event visibility projection.
_SOURCE_ATTEMPT_CORE = "d51daa4e2ce571eaaa4c4a72e03e7e877008c3df2529aef197968f8e9fa760dc"
COMPATIBLE_CORE_MIGRATIONS |= frozenset(
    (previous, _SOURCE_ATTEMPT_CORE)
    for previous in {digest for pair in COMPATIBLE_CORE_MIGRATIONS for digest in pair}
)
_SOURCE_ATTEMPT_KNOWLEDGE = "ca679403a3cee4340e78334a87ebccb376de5e391e5202bd672f60a1c50cb94b"
COMPATIBLE_KNOWLEDGE_MIGRATIONS |= frozenset(
    (previous, _SOURCE_ATTEMPT_KNOWLEDGE)
    for previous in {digest for pair in COMPATIBLE_KNOWLEDGE_MIGRATIONS for digest in pair}
)

# Manual trade threads are stored independently of existing market evidence.
_TRADE_THREAD_CORE = "e26da07398d1d03aa85ef0f050404f5205f3a595ebf1ad88411c33ccba03a6b4"
COMPATIBLE_CORE_MIGRATIONS |= frozenset(
    (previous, _TRADE_THREAD_CORE)
    for previous in {digest for pair in COMPATIBLE_CORE_MIGRATIONS for digest in pair}
)

# Existing operations keep their receipts. The new checks apply to subsequent writes.
_TRADE_THREAD_RECEIPT_CORE = "e85b3639adb303010dc04ad9f3c056f7c9e46da63db4bc32c07aed10f3702f5a"
COMPATIBLE_CORE_MIGRATIONS |= frozenset(
    (previous, _TRADE_THREAD_RECEIPT_CORE)
    for previous in {digest for pair in COMPATIBLE_CORE_MIGRATIONS for digest in pair}
)

# Exact no-op replays preserve the manual receipts already present in old journals.
_TRADE_THREAD_REPLAY_CORE = "5d83df066b875dbee33177ebee2bca7b92e1b1a593159204f9f4f5c0dad58c2c"
COMPATIBLE_CORE_MIGRATIONS |= frozenset(
    (previous, _TRADE_THREAD_REPLAY_CORE)
    for previous in {digest for pair in COMPATIBLE_CORE_MIGRATIONS for digest in pair}
)

# Add a read-only XNYS projection and refresh its context-summary audit hash.
_THREAD_FRAME_CORE = "73604fdc01199d14f95d6172c700fcd61a897f2477e4ae6d8481b280be5cf5d1"
COMPATIBLE_CORE_MIGRATIONS |= frozenset(
    (previous, _THREAD_FRAME_CORE)
    for previous in {digest for pair in COMPATIBLE_CORE_MIGRATIONS for digest in pair}
)
_THREAD_FRAME_KNOWLEDGE = "c0736756da32c7137e8ff5a6e1e9b9dc268948f670be2434f82c53016bb3b9d5"
COMPATIBLE_KNOWLEDGE_MIGRATIONS |= frozenset(
    (previous, _THREAD_FRAME_KNOWLEDGE)
    for previous in {digest for pair in COMPATIBLE_KNOWLEDGE_MIGRATIONS for digest in pair}
)

# News families and thread work leases add independent journal projections.
_THREAD_MONITOR_CORE = "712ff1dd4fe8afa8960b500c7851e30a6d7a0277dc0307dac8b389d853d54feb"
COMPATIBLE_CORE_MIGRATIONS |= frozenset(
    (previous, _THREAD_MONITOR_CORE)
    for previous in {digest for pair in COMPATIBLE_CORE_MIGRATIONS for digest in pair}
)

# Independent source clocks, frozen Jev projections and separate replay views
# add tables or derived reads. All listed predecessors preserve the raw tape.
_THREAD_AGENT_CORE = "d2c6881e3aa8dfc21990b45769199e2ebde76e2cfe171f33778202bec9f0e278"
_THREAD_AGENT_PREDECESSORS = {
    "5c872d74a0becb7cfb611a275b389298ff5258269172723855b487ab69deb61b",
    "7a5a8ab0501a77b46ee23d9b742d9266d7ceaf19772c25a6c30c431e6d15fd1d",
    "013842ebb9a417fc46294eb3ee42429df7009cbf25506d518a9d1b08f429ebf2",
    "431454558e142ccdb1f4c68a434cb1289e745c5b5d940eda2f72cf06a558ee13",
    "b6b1d4b4792d13e24e322675b23d83b3588219b76d9d521dc8a0919f652a2c4e",
    "6e524c03bdf01b837207f33fa90f90471cc54cd87931205e388952e1b7aeb284",
    "5a1dd4c4c211f562081f3690adc6a84ca6b02fcb88da70c433d807c7ce201911",
    "c99b215875d4eb0cdbec56835a4e4a9fe5827e7c448e3ff88dff01e40c10ab6a",
    "5e9e1165abeb6e739ae870c445a6caef0280af49515878055724022dcb5d4a49",
    "178dc903838eb819e65c9b50784a50c6335d2ae431ffb393d2010a77723198c4",
} | {digest for pair in COMPATIBLE_CORE_MIGRATIONS for digest in pair}
COMPATIBLE_CORE_MIGRATIONS |= frozenset(
    (previous, _THREAD_AGENT_CORE) for previous in _THREAD_AGENT_PREDECESSORS
)

# Refresh the stored code mappings for the replay presentation and clocks.
_THREAD_AGENT_KNOWLEDGE = "65c2a94e32a71b231e283979ff9fdb45935f1e9aaa1bc5ffc9d58b6d4233a691"
COMPATIBLE_KNOWLEDGE_MIGRATIONS |= frozenset(
    (previous, _THREAD_AGENT_KNOWLEDGE)
    for previous in {digest for pair in COMPATIBLE_KNOWLEDGE_MIGRATIONS for digest in pair} | {"83b679e9d250498332c31ca7693a2643a2bf1668c550d4d42f8023a4f3c3b1cb"}
)

# Optional capture of successful Jev HTTP response bytes adds replay provenance.
# The decision calculations, input checks and persisted journal schema are unchanged.
_JEV_RESPONSE_CAPTURE_CORE = "a4dcfe7113b32dc3fae20a0d9b2c0c4402cf2702c0c0edb380d73ea7b03d70ed"
COMPATIBLE_CORE_MIGRATIONS |= frozenset(
    (previous, _JEV_RESPONSE_CAPTURE_CORE) for previous in _THREAD_AGENT_PREDECESSORS | {_THREAD_AGENT_CORE}
)

# The issuer policy is opt-in. Existing ledgers retain their original plan,
# closed-bar calculations, and immutable archived requests and choices.
_GOVERNANCE_CORE = "e23b2d156ad0283041f51aacca07c147390760020c2e0bd733b05f53f36f2c08"
COMPATIBLE_CORE_MIGRATIONS |= frozenset(
    (previous, _GOVERNANCE_CORE) for previous in _THREAD_AGENT_PREDECESSORS | {_THREAD_AGENT_CORE, _JEV_RESPONSE_CAPTURE_CORE}
)
