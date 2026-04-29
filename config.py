import os
from pathlib import Path
from dotenv import load_dotenv

load_dotenv()

BASE_DIR = Path(__file__).parent
ARTICLES_DIR = BASE_DIR / "articles"
REPORTS_DIR = BASE_DIR / "reports"

ARTICLES_DIR.mkdir(exist_ok=True)
REPORTS_DIR.mkdir(exist_ok=True)

JOURNALS = {
    "Nature": "https://www.nature.com/nature.rss",
    "Nature Photonics": "https://www.nature.com/nphoton.rss",
    "Nature Nanotechnology": "https://www.nature.com/nnano.rss",
    "Nature Physics": "https://www.nature.com/nphys.rss",
    "Nature Electronics": "https://www.nature.com/natelectron.rss",
    "Nature Sensors": "https://www.nature.com/natsensors.rss",
    "Nature Communications": "https://www.nature.com/ncomms.rss",
    "npj Quantum Information": "https://www.nature.com/npjqi.rss",
}

QUANTUM_KEYWORDS = [
    "quantum", "qubit", "qubits", "qutrit", "entanglement", "entangled",
    "superposition", "decoherence", "coherence", "teleportation",
    "quantum dot", "quantum well", "quantum wire", "quantum cascade",
    "quantum key", "qkd", "quantum cryptography", "quantum network",
    "quantum repeater", "quantum memory", "quantum state", "quantum gate",
    "quantum computing", "quantum computer", "quantum simulation",
    "quantum emulator", "quantum processor", "quantum annealer",
    "quantum sensing", "quantum sensor", "quantum metrology",
    "quantum imaging", "quantum lithography", "quantum optics",
    "quantum photonics", "quantum electrodynamics", "quantum transduction",
    "quantum transducer", "quantum information", "quantum error",
    "quantum algorithm", "quantum supremacy", "quantum advantage",
    "quantum phase", "quantum interference", "quantum correlation",
    "quantum fluctuation", "quantum noise", "quantum limit",
    "quantum measurement", "quantum tomography", "quantum control",
    "quantum bit", "photon pair", "photon source", "single-photon",
    "single photon", "two-photon", "entangled photon",
    "spontaneous parametric down", "spdc", "quantum walk",
    "quantum channel", "quantum capacity", "quantum illumination",
    "quantum radar", "quantum lidar", "quantum imaging",
    "no-cloning", "bell inequality", "bell state",
    "ghz state", "w state", "cluster state", "graph state",
    "spin qubit", "superconducting qubit", "ion trap",
    "trapped ion", "nitrogen-vacancy", "nv center", "nv centre",
    "silicon vacancy", "colour center", "color center",
    "quantum emitter", "quantum light", "non-classical light",
    "squeezed state", "squeezed light", "quantum-limited",
    "sub-shot-noise", "heisenberg limit", "quantum fisher",
    "topological photonics", "topological quantum",
    "photon blockade", "polariton", "exciton-polariton",
]

CSTCLOUD_USERNAME = os.getenv("CSTCLOUD_USERNAME", "")
CSTCLOUD_PASSWORD = os.getenv("CSTCLOUD_PASSWORD", "")

DEEPSEEK_API_KEY = os.getenv("DEEPSEEK_API_KEY", "")
DEEPSEEK_BASE_URL = os.getenv("DEEPSEEK_BASE_URL", "https://api.deepseek.com")

SPRINGER_API_KEY = os.getenv("SPRINGER_API_KEY", "")
SPRINGER_API_URL = "https://api.springernature.com/meta/v2/json"

LOOKBACK_DAYS = 3  # check articles published within this many days
