FROM ghcr.io/agent-infra/sandbox:latest
LABEL maintainer="melobio" description="Bio-agent sandbox for gene assembly"

USER root

# Miniforge conda for Bioconda command-line tools.
# The upstream sandbox image now ships with Miniforge.  Older base images did
# not, so keep the installer as a compatibility fallback instead of trying to
# overwrite an existing prefix (which makes every release-bound rebuild fail
# before the application code is even copied in).
RUN if [ ! -x /opt/conda/bin/conda ]; then \
      wget -q https://github.com/conda-forge/miniforge/releases/latest/download/Miniforge3-Linux-$(uname -m).sh \
        -O /tmp/miniforge.sh && bash /tmp/miniforge.sh -b -p /opt/conda && rm /tmp/miniforge.sh; \
    fi
ENV PATH="/opt/conda/bin:$PATH"

# Debian packages are kept as a fast, robust baseline for local AIO demos.  The
# conda layer remains useful for bioconda packages when network/build context
# allows it, but the scripts below should not depend on conda being available at
# runtime.
RUN apt-get update && apt-get install -y --no-install-recommends \
    curl \
    minimap2 \
    ncbi-blast+ \
    primer3 \
    samtools \
    && rm -rf /var/lib/apt/lists/*

RUN conda install -y -c bioconda -c conda-forge \
    python=3.13 \
    blast \
    cd-hit \
    minimap2 \
    primer3-py \
    samtools \
    vsearch \
    && conda clean -afy

# Install bioinformatics packages into the sandbox's default conda Python.
RUN pip install --no-cache-dir \
    biopython \
    dnachisel \
    pandas \
    numpy \
    pyyaml \
    joblib \
    more-itertools \
    tqdm \
    regex \
    jsonargparse \
    networkx \
    matplotlib \
    openpyxl \
    primer3-py \
    pysam \
    gget \
    bioservices \
    xlwt \
    requests \
    ViennaRNA

# The sandbox API and Jupyter kernels run with the base image's Python 3.12,
# not the conda interpreter above.  Use ``python -m pip`` because the base
# image intentionally exposes pip3/pip3.12 but no unversioned ``pip`` script.
# These imports are required by the executable gene-assembly path, so a failed
# install must fail the image build instead of being hidden by ``|| true``.
RUN /opt/python3.12/bin/python -m pip install --no-cache-dir \
    biopython \
    dnachisel \
    openpyxl \
    primer3-py \
    pysam \
    requests \
    ViennaRNA \
    && /opt/python3.12/bin/python -c \
        "import Bio, dnachisel, openpyxl, primer3, pysam, requests, RNA"

# agent-sandbox's execute_code endpoint currently requests the installed
# ``python3.10`` kernelspec by default.  Keep that public execution path usable
# as well; production run_command uses the conda interpreter, while integration
# and SDK clients exercise this kernel directly.
RUN /usr/bin/python3.10 -m pip install --no-cache-dir \
    dnachisel \
    primer3-py \
    pysam \
    ViennaRNA \
    && /usr/bin/python3.10 -c "import dnachisel, primer3, pysam, RNA"

# Primerize (DMAP compatibility patch for Python 3).
COPY Primerize/primerize/ /opt/tools/primerize/
ENV PYTHONPATH="/opt/tools"

# Workspace. Keep /home/gem writable before the base sandbox entrypoint creates
# the gem user; otherwise a plain `docker run bio-agent-sandbox:latest` fails
# while bootstrapping dotfiles.
RUN mkdir -p /home/gem/workspace /home/gem/bucket /home/user/bucket \
    && chown -R 1000:1000 /home/gem \
    && chown 1000:1000 /home/user /home/user/bucket \
    && chmod 775 /home/gem/workspace /home/gem/bucket /home/user /home/user/bucket

# A bind mount replaces the ownership baked into /home/user/bucket.  Restore
# only the per-session mount root at startup (never recurse through user files)
# before the sandbox services drop privileges to uid 1000.
ENTRYPOINT ["/bin/bash", "-c", "mkdir -p /home/user/bucket && chown 1000:1000 /home/user /home/user/bucket && chmod 775 /home/user /home/user/bucket && chown -R 1000:1000 /home/gem 2>/dev/null; exec /opt/gem/run.sh"]

# Disable tqdm progress bars so ANSI control codes do not pollute tool output.
ENV TQDM_DISABLE=1

# This image is a compute sandbox: registered AIO_DNA tools use Python/shell
# execution and dedicated HTTP clients, not Chromium or the browser MCP server.
# Disable both by default so even an ad-hoc `docker run` cannot create unbounded
# BrowserMetrics files. An operator can still opt in explicitly with `-e
# DISABLE_BROWSER=false -e DISABLE_MCP_BROWSER=false` for a separate browser
# workload profile. Keep this metadata-only layer last so profile changes retain
# the expensive apt/conda/pip build cache.
ENV AIO_DNA_SANDBOX_PROFILE=headless-compute-v1 \
    DISABLE_BROWSER=true \
    DISABLE_MCP_BROWSER=true

# Bind the runtime image to the canonical release plus the exact local build
# inputs checked by the release gate.  ``sandbox-source-sha256`` has one meaning
# everywhere: components.sandbox_source.sha256 from the generated release
# fingerprint.  The separate build-inputs label is only granular evaluator
# evidence and must never be consumed as the canonical release component.
ARG AIO_DNA_RELEASE_ID
ARG AIO_DNA_SANDBOX_SOURCE_SHA256
ARG AIO_DNA_SANDBOX_BUILD_INPUTS_SHA256
ARG AIO_DNA_SANDBOX_DOCKERFILE_SHA256
ARG AIO_DNA_SANDBOX_DOCKERIGNORE_SHA256
ARG AIO_DNA_SANDBOX_PRIMERIZE_SHA256
RUN case "$AIO_DNA_RELEASE_ID" in sha256:*) ;; *) exit 1 ;; esac \
    && case "$AIO_DNA_SANDBOX_SOURCE_SHA256" in sha256:*) ;; *) exit 1 ;; esac \
    && case "$AIO_DNA_SANDBOX_BUILD_INPUTS_SHA256" in sha256:*) ;; *) exit 1 ;; esac \
    && case "$AIO_DNA_SANDBOX_DOCKERFILE_SHA256" in sha256:*) ;; *) exit 1 ;; esac \
    && case "$AIO_DNA_SANDBOX_DOCKERIGNORE_SHA256" in sha256:*) ;; *) exit 1 ;; esac \
    && case "$AIO_DNA_SANDBOX_PRIMERIZE_SHA256" in sha256:*) ;; *) exit 1 ;; esac
LABEL org.aio-dna.release-id="$AIO_DNA_RELEASE_ID" \
      org.aio-dna.sandbox-source-sha256="$AIO_DNA_SANDBOX_SOURCE_SHA256" \
      org.aio-dna.sandbox.build-inputs-sha256="$AIO_DNA_SANDBOX_BUILD_INPUTS_SHA256" \
      org.aio-dna.sandbox.dockerfile-sha256="$AIO_DNA_SANDBOX_DOCKERFILE_SHA256" \
      org.aio-dna.sandbox.dockerignore-sha256="$AIO_DNA_SANDBOX_DOCKERIGNORE_SHA256" \
      org.aio-dna.sandbox.primerize-sha256="$AIO_DNA_SANDBOX_PRIMERIZE_SHA256"
