"""Verify InfraGuard Bash diagnostic signatures using the Python Master."""

import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

import sys

sys.path.insert(
    0,
    str(Path(__file__).resolve().parents[1] / "master"),
)

import receiver

class DiagnosticSignatureTests(unittest.TestCase):
    """Test cross-language diagnostic signature compatibility."""

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)

        self.root = Path(self.temp_dir.name)
        self.registry = self.root / "registry"
        self.registry.mkdir()

        self.agent_id = str(uuid4())
        self.private_key = self.root / "agent.key"
        self.public_key = self.root / "agent.pub"

        subprocess.run(
            [
                "openssl", "genpkey",
                "-algorithm", "Ed25519",
                "-out", str(self.private_key),
            ],
            check=True,
            capture_output=True,
        )

        subprocess.run(
            [
                "openssl", "pkey",
                "-in", str(self.private_key),
                "-pubout",
                "-out", str(self.public_key),
            ],
            check=True,
            capture_output=True,
        )

        (self.registry / self.agent_id).write_text(
            json.dumps({
                "agent_id": self.agent_id,
                "public_key": self.public_key.read_text(),
            }),
            encoding="utf-8",
        )

    def make_signed_message(self):
        """Sign a diagnostic using the Agent's canonical message contract."""
        message = {
            "protocol_version": "1",
            "message_type": "diagnostic_result",
            "message_id": str(uuid4()),
            "agent_id": self.agent_id,
            "timestamp": "2026-11-04T00:00:00Z",
            "payload": {
                "result": {
                    "component": "cpu",
                    "timestamp": "2026-11-04T00:00:00Z",
                    "status": "OK",
                    "metrics": {
                        "usage_percent": "25",
                        "load average": "1.20",
                    },
                },
            },
        }

        metrics = message["payload"]["result"]["metrics"]

        canonical_metrics = ",".join(
            f"{json.dumps(name)}:{json.dumps(metrics[name])}"
            for name in sorted(metrics)
        )

        canonical = "|".join([
            "1",
            "diagnostic_result",
            message["message_id"],
            message["agent_id"],
            message["timestamp"],
            "cpu",
            message["timestamp"],
            "OK",
            canonical_metrics,
        ])
        # Ed25519 signs the complete canonical message as raw input.
        canonical_path = self.root / "canonical-message.txt"
        canonical_path.write_bytes(canonical.encode("utf-8"))

        signature = subprocess.run(
            [
                "openssl", "pkeyutl",
                "-sign",
                "-rawin",
                "-inkey", str(self.private_key),
                "-in", str(canonical_path),
            ],
            check=True,
            capture_output=True,
        ).stdout

        import base64

        message["authentication"] = {
            "algorithm": "Ed25519",
            "signature": base64.b64encode(signature).decode(),
        }

        return message

    def test_valid_diagnostic_signature(self):
        """Accept an authentic diagnostic signature."""
        message = self.make_signed_message()

        with patch.object(receiver, "REGISTRY_DIR", self.registry):
            valid, reason = receiver.verify_message_signature(message)

        self.assertTrue(valid, reason)

    def test_tampered_diagnostic_signature(self):
        """Reject a diagnostic modified after signing."""
        message = self.make_signed_message()
        message["payload"]["result"]["metrics"]["usage_percent"] = "99"

        with patch.object(receiver, "REGISTRY_DIR", self.registry):
            valid, reason = receiver.verify_message_signature(message)

        self.assertFalse(valid)


    def test_bash_agent_signature_compatibility(self):
        """Verify a real Bash Agent signature using the Python Master."""
        project_root = Path(__file__).resolve().parents[1]

        bash_script = r'''

        set -e

        # Load the actual Agent diagnostic pipeline.
        source "$PROJECT_ROOT/agent/diagnostic.sh"

        # Use an isolated test identity and private key.
        AGENT_RUNTIME_ID="$TEST_AGENT_ID"
        AGENT_PRIVATE_KEY="$TEST_PRIVATE_KEY"

        # Prepare deterministic diagnostic results.
        declare -p RESULT_METADATA RESULT_METRICS >/dev/null

        RESULT_METADATA=()
        RESULT_METRICS=()

        RESULT_METADATA["component"]="cpu"
        RESULT_METADATA["timestamp"]="2026-11-04T00:00:00Z"
        RESULT_METADATA["status"]="OK"

        RESULT_METRICS["usage_percent"]="25"
        RESULT_METRICS["load average"]="1.20"

        # Execute the actual Agent message creation and signing function.
        create_agent_diagnostic_message

        # Output the signed message for Python verification.
        format_message_json'''

        environment = os.environ.copy()
        environment.update({
            "PROJECT_ROOT": str(project_root),
            "TEST_PRIVATE_KEY": str(self.private_key),
            "TEST_AGENT_ID": self.agent_id,
        })

        result = subprocess.run(
            ["bash", "-c", bash_script],
            env=environment,
            capture_output=True,
            text=True,
            check=True,
        )

        message = json.loads(result.stdout)

        with patch.object(receiver, "REGISTRY_DIR", self.registry):
            valid, reason = receiver.verify_message_signature(message)

        self.assertTrue(valid, reason)
        self.assertEqual(
            message["payload"]["result"]["metrics"]["load average"],
            "1.20",
        )
        # A diagnostic must fail verification if its metrics change
        # after the Bash Agent signs the message.
        message["payload"]["result"]["metrics"]["usage_percent"] = "99"

        with patch.object(receiver, "REGISTRY_DIR", self.registry):
            valid, reason = receiver.verify_message_signature(message)

        self.assertFalse(valid)
        self.assertEqual(reason, "Invalid message signature.")
    def test_invalid_agent_id_rejected_before_registry_access(self):
        """Reject malformed Agent IDs before accessing registry files."""
        message = self.make_signed_message()
        message["agent_id"] = "../invalid-agent"

        with patch.object(receiver, "REGISTRY_DIR", self.registry):
            valid, reason = receiver.verify_message_signature(message)

        self.assertFalse(valid)
        self.assertEqual(reason, "Invalid Agent ID.")
if __name__ == "__main__":
    unittest.main()
