"""RunPod Serverless entry point. The Worker calls /run with {"input": job} (see ../worker), or
/runsync with {"input": {"probe": true}} to check the machine."""

import runpod

import enhance


def handler(event):
    job = event.get("input") or {}
    if job.get("probe"):
        return enhance.probe_machine()
    return enhance.run_job(job)


if __name__ == "__main__":
    runpod.serverless.start({"handler": handler})
