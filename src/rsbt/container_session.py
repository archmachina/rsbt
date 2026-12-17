"""ContainerSession: builds, tags, logs in to a registry for, and pushes a container image."""

import time

import rsbt

from .exceptions import CommandException, val_arg
from .log import logger

# Default number of attempts, and the backoff schedule between them, for
# ContainerSession.tag_exists's retry of possibly transient registry failures
_TAG_CHECK_MAX_ATTEMPTS = 4
_TAG_CHECK_INITIAL_BACKOFF_SECONDS = 5.0
_TAG_CHECK_BACKOFF_MULTIPLIER = 2.0


def classify_manifest_inspect(returncode, output):
    """Classify the result of a "<engine> manifest inspect" for an image tag.

    Returns "present" when the tag exists, "absent" when the registry says it
    doesn't, "denied" for an authentication/authorisation failure (which a
    retry won't fix), or "transient" for anything else, such as a DNS,
    connection or registry server error, which is worth retrying.
    """
    # The tag exists: inspect printed its manifest
    if returncode == 0:
        return "present"

    # The registry answered, but has no manifest under this tag
    lowered = (output or "").lower()
    if "no such manifest" in lowered or "manifest unknown" in lowered:
        return "absent"

    # Bad or missing credentials, which won't change on a retry
    if "denied" in lowered or "unauthorized" in lowered:
        return "denied"

    return "transient"


class ContainerSession:
    """Builds, tags, logs in to a registry for, and pushes a container image."""

    def __init__(self, container_image, docker_file, container_dir):
        val_arg(isinstance(container_image, str), "Invalid container_image argument. Must be str")
        val_arg(container_image != "", "Empty container_image argument")
        val_arg(isinstance(docker_file, str), "Invalid docker_file argument. Must be str")
        val_arg(docker_file != "", "Empty docker_file argument")
        val_arg(isinstance(container_dir, str), "Invalid container_dir argument. Must be str")
        val_arg(container_dir != "", "Empty container_dir argument")

        self.engine = "docker"
        self.docker_file = docker_file
        self.container_dir = container_dir
        self.container_image = container_image
        self.build_args = []
        self.tags = []
        self.other_build_args = ""

    def build(self):
        """Build the image, tagged with every entry in self.tags."""
        cmd = [f"{self.engine} build -f {self.docker_file} {self.container_dir}"]
        cmd = cmd + [f"--build-arg {x}" for x in self.build_args]
        cmd = cmd + [f"--tag {self.container_image}:{x}" for x in self.tags]
        cmd = cmd + [self.other_build_args]

        rsbt.bash(" ".join(cmd))

    def login(self, registry, username, password):
        """Log the container engine in to registry with username/password."""
        rsbt.bash(
            f"{self.engine} login --password-stdin"
            f' -u "{username}"'
            f' "{registry}" <'
            ' <(echo "$REGISTRY_PASSWORD")',
            env={"REGISTRY_PASSWORD": password},
        )

    def push(self):
        """Push every tag in self.tags to the registry."""
        for tag in self.tags:
            rsbt.bash(f"{self.engine} push {self.container_image}:{tag}")

    def tag_exists(
        self,
        tag,
        *,
        attempts=_TAG_CHECK_MAX_ATTEMPTS,
        initial_backoff_seconds=_TAG_CHECK_INITIAL_BACKOFF_SECONDS,
    ):
        """Whether container_image:tag is already in the registry.

        Useful for skipping a rebuild when an image for the same content was
        already built and pushed, so a tag that's meant to identify fixed
        content is never overwritten with different bytes.

        Needs login() first for a private repository. Retries possibly
        transient failures (network errors, registry 5xx) up to attempts
        times in total, waiting initial_backoff_seconds before the first
        retry and doubling the wait on each later one. Raises
        CommandException if the registry denies access or every attempt
        fails, rather than guessing: a wrong "absent" only costs a rebuild,
        but a wrong "present" would skip pushing an image that something
        then can't pull.
        """
        val_arg(isinstance(tag, str), "Invalid tag argument. Must be str")
        val_arg(tag != "", "Empty tag argument")
        val_arg(
            isinstance(attempts, int) and not isinstance(attempts, bool) and attempts >= 1,
            "Invalid attempts argument. Must be an int of at least 1",
        )
        val_arg(
            isinstance(initial_backoff_seconds, (int, float))
            and not isinstance(initial_backoff_seconds, bool)
            and initial_backoff_seconds >= 0,
            "Invalid initial_backoff_seconds argument. Must be a non-negative number",
        )

        image = f"{self.container_image}:{tag}"
        backoff_seconds = initial_backoff_seconds

        # Ask the registry for the tag's manifest, retrying only failures
        # that may be transient
        for attempt in range(1, attempts + 1):
            result = rsbt.bash(
                f"{self.engine} manifest inspect {image}", capture=True, ignore_rc=True
            )
            outcome = classify_manifest_inspect(result.returncode, result.stdout)

            # A definite answer from the registry ends the check
            if outcome == "present":
                return True
            if outcome == "absent":
                return False

            # Access was refused, so fail now rather than retrying
            if outcome == "denied":
                logger.error("Registry denied access checking for %s: %s", image, result.stdout)
                raise CommandException(f"Registry denied access checking for {image}")

            # A possibly transient failure: wait and retry, unless out of attempts
            logger.warning(
                "Checking for %s failed (attempt %d/%d): %s",
                image,
                attempt,
                attempts,
                result.stdout,
            )
            if attempt < attempts:
                time.sleep(backoff_seconds)
                backoff_seconds *= _TAG_CHECK_BACKOFF_MULTIPLIER

        # Every attempt failed, so the tag's presence is unknown
        raise CommandException(f"Could not check for {image} after {attempts} attempts")
