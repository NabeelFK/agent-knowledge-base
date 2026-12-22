"""Plain-language setup labels shared by the desktop and terminal."""

PAGES = {
    "paths": (
        "AKB keeps its database, notes, media and supporting files in this folder.",
        "Choose a folder separate from the installer’s application folder.",
    ),
    "topics": (
        "AKB uses your interests to decide which new items to turn into notes.",
        "Changing interests leaves earlier assessments and notes in place. "
        "You can ask AKB to recheck them against your new interests.",
    ),
    "relevance": (
        "Choose whether search includes items that AKB marked irrelevant.",
        "You can override this preference for an individual search.",
    ),
    "intelligence": (
        "Choose where AKB checks your interests, understands video frames and writes notes.",
        "You can choose a different AI service for each task.",
    ),
    "models": (
        "Reuse installed tools to extract audio, transcribe speech and read on-screen text.",
        "Browse for a tool or model if AKB cannot find it. Downloads require your action.",
    ),
    "storage": (
        "Choose how long AKB keeps downloaded videos and when it has enough system resources to process new content.",
        "This affects video files AKB downloads. Online posts are unaffected. Notes, saved evidence and resources have separate settings.",
    ),
    "obsidian": (
        "AKB can write Markdown notes to an Obsidian vault. You can also skip Obsidian.",
        "A vault is a folder of notes that Obsidian can open.",
    ),
    "capture": (
        "Save pages, links and selected text with the Send to AKB browser extension.",
        "The extension writes captures to a folder AKB reads during a scan or when the monitor runs.",
    ),
    "telegram": (
        "Send links and files to your Telegram bot. AKB collects them for processing on your computer.",
        "Telegram keeps undelivered updates for up to 24 hours while AKB is offline.",
    ),
    "permissions": (
        "Connect a coding assistant so it can use the knowledge you save in AKB.",
        "The connection uses MCP. An assistant that runs online may send retrieved content to its AI provider.",
    ),
    "tray": (
        "Choose when AKB collects and processes what you send. You can pause or stop it from AKB Tray.",
        "Starting at sign-in registers the monitor for your Windows account.",
    ),
}

MODE_HELP = {
    "existing": "Keep your saved choices. You can still change how AKB handles each task.",
    "fully_local": "Use Ollama to run AI on this computer.",
    "fully_external": "Send the content you approve to an online AI service.",
    "hybrid": "Choose which work stays on this computer and which goes to a cloud provider.",
    "offline": "Keep the local model defaults. Starting processing can still use Ollama if it is running.",
}

OPERATIONS = {
    "relevance": ("Check if content matches your interests", ""),
    "vision": ("Understand video frames", ""),
    "synthesis": ("Create knowledge notes", ""),
    "reassessment": ("Recheck previously processed content", ""),
}

TOPIC_GROUPS = (
    (
        "Technology and design",
        (
            ("software development", "Software development"),
            ("AI engineering", "AI engineering"),
            ("UI/UX and digital product design", "Digital product design and UX"),
            ("mobile development", "Mobile development"),
            ("game development", "Game development"),
            ("cybersecurity", "Cybersecurity"),
        ),
    ),
    (
        "Creative work and publishing",
        (
            ("3D and Blender workflows", "3D and Blender"),
            ("photography and videography", "Photography and video"),
            ("digital marketing", "Digital marketing"),
            ("SEO", "Search engine optimization"),
            ("copywriting", "Copywriting"),
        ),
    ),
    (
        "Business and learning",
        (
            ("business and entrepreneurship", "Business and entrepreneurship"),
            ("finance and economics", "Finance and economics"),
            ("productivity", "Productivity"),
            ("education and research", "Education and research"),
        ),
    ),
)

AGENT_HELP = {
    "knowledge-worker": "Read, capture and edit knowledge, organize collections, adjust relevance and run local processing. No cloud AI, media downloads, deletion or settings changes.",
    "": "Leave the current policy in place.",
    "disabled": "Block agent access to this configuration.",
    "read-only": "Search and read notes, resources and queue status. Start here.",
    "inbox-capture": "Search your notes and add links to the inbox for later processing.",
    "knowledge-editor": "Save notes, update resource details and organize collections. Processing and downloads require separate permission.",
}

CONSULTATION_HELP = {
    "explicit": "Consult AKB only when you explicitly request or authorize it for a task. Default.",
    "context_aware": "Proactively search existing knowledge when it could meaningfully improve a relevant task. Skips trivial or unrelated requests.",
    "always": "Search existing knowledge at the start of substantive tasks where it could reasonably contribute. Avoids greetings, trivial tasks and redundant searches.",
}

PERMISSION_COPY = {
    "knowledge.read": ("Find and read knowledge", "Search notes and view imported sources."),
    "knowledge.write": (
        "Save supplied knowledge",
        "Save text or information given directly to the agent.",
    ),
    "knowledge.import": (
        "Import approved local files",
        "Read files only in locations you approved for import.",
    ),
    "evidence.read": (
        "Read saved evidence",
        "View retained excerpts and other saved source evidence.",
    ),
    "visuals.read": (
        "View saved visual references",
        "Read screenshots and frames that AKB has registered.",
    ),
    "visuals.review": (
        "Change visual review decisions",
        "Change which saved visuals have been accepted or rejected.",
    ),
    "resources.read": (
        "Search saved resources",
        "Find resources in AKB and read their details and searchable excerpts.",
    ),
    "resources.write": (
        "Add or update resource details",
        "Save a resource entry or correct details such as its title and link.",
    ),
    "resources.acquire": (
        "Attach existing files",
        "Attach supported material that you already obtained. This cannot download files.",
    ),
    "resources.verify": (
        "Change resource verification",
        "Record whether a resource has been verified. This does not check it for you.",
    ),
    "collections.read": ("View collections", "See collections and which items belong to them."),
    "collections.write": (
        "Create or rename collections",
        "Add collections and change their names or descriptions.",
    ),
    "collections.membership": (
        "Organize collection items",
        "Add or remove items from a collection without deleting the items.",
    ),
    "collections.delete": (
        "Request collection deletion",
        "Request removal of a collection and its membership links. Deletion still requires approval.",
    ),
    "relevance.read": (
        "View relevance decisions",
        "See whether AKB marked an item as relevant and whether you changed that decision.",
    ),
    "relevance.write": (
        "Change relevance decisions",
        "Mark content as relevant or irrelevant, or restore AKB’s decision.",
    ),
    "config.read": ("View AKB settings", "See settings with secrets and private values hidden."),
    "config.write": (
        "Change AKB settings",
        "Edit allowed settings. Protected settings and agent permissions stay under your control.",
    ),
    "reassessment.plan": (
        "Plan a relevance recheck",
        "Choose items to recheck and view progress, without running AI.",
    ),
    "reassessment.execute": (
        "Run a relevance recheck",
        "Record updated decisions that can change which items are eligible for processing.",
    ),
    "intelligence.local": ("Use local AI", "Send limited evidence to Ollama on this computer."),
    "intelligence.external": (
        "Use cloud AI",
        "Send limited evidence to a cloud service you separately authorized.",
    ),
    "processing.inspect": ("View processing progress", "See the state of content being processed."),
    "processing.execute": (
        "Process saved content",
        "Start media extraction or processing within the configured limits.",
    ),
    "inbox.read": ("View the inbox", "See what has been submitted and its status."),
    "inbox.submit": (
        "Add items to the inbox",
        "Save a submission for later without downloading it.",
    ),
    "queue.read": ("View queued work", "Check pending jobs, scheduling and retry information."),
    "queue.prioritize": ("Change job priority", "Move work up or down the processing queue."),
    "queue.pause": (
        "Pause waiting jobs",
        "Stop selected jobs from starting until they are resumed.",
    ),
    "queue.resume": ("Resume paused jobs", "Let paused jobs run when resources are available."),
    "queue.cancel": ("Cancel jobs", "Remove waiting jobs or ask a running job to stop."),
    "queue.retry": ("Retry failed jobs", "Retry eligible jobs within their retry limits."),
    "queue.reprocess": (
        "Queue an item again",
        "Add a job to process previously handled content again.",
    ),
    "queue.reassess": (
        "Queue a relevance recheck",
        "Schedule a job to recheck whether existing items match your interests.",
    ),
    "queue.download": (
        "Approve a job’s download",
        "Allow one download for the specific processing job you approve.",
    ),
    "monitor.read": ("Check whether AKB is running", "See if background processing is active."),
    "resources.inspect": (
        "Check available system resources",
        "Measure available memory, disk space or other local resources.",
    ),
    "providers.runtime.read": (
        "View recent AI service status",
        "Read saved scheduling information without contacting the service.",
    ),
    "sources.register": (
        "Save a public link",
        "Add a public source address without visiting or downloading it.",
    ),
    "sources.acquire": (
        "Look up public source details",
        "Contact a public source to expand a short link or retrieve details.",
    ),
    "index.manage": (
        "Refresh search indexes",
        "Synchronize or rebuild the indexes AKB uses for search.",
    ),
    "external.fetch": (
        "Download media or model files",
        "Retrieve approved files from an external destination. Download limits still apply.",
    ),
    "retention.manage": (
        "Run storage cleanup",
        "Inspect and apply your retention settings. Cleanup may delete downloaded files.",
    ),
    "destructive.execute": (
        "Carry out approved deletions",
        "Perform destructive actions only when a trusted approval authorizes them.",
    ),
}
