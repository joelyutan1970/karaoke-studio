"""
Stand-alone render process. Started by app.py as:

    python render_worker.py <job_id>

It runs independently of Streamlit, so reruns, closed tabs and even a
restarted Streamlit server do not interrupt a render. All state is reported
through karaoke_work/jobs/<job_id>/job.json.
"""
import os
import sys
import time
import traceback
from pathlib import Path

import karaoke_core as core


def fmt_duration(seconds):
    seconds = int(max(0, seconds))
    m, s = divmod(seconds, 60)
    h, m = divmod(m, 60)
    return f"{h}h {m:02d}m" if h else (f"{m}m {s:02d}s" if m else f"{s}s")


def main():
    job_id = sys.argv[1]
    core.update_job(job_id, pid=os.getpid())
    job = core.read_job(job_id)
    if job is None:
        sys.exit(f"Unknown job: {job_id}")

    part, final = Path(job["part_path"]), Path(job["output_path"])
    log_path = core.job_dir(job_id) / "ffmpeg.log"
    holds_slot = False
    try:
        core.acquire_render_slot(job_id)          # status stays "queued" while waiting
        holds_slot = True
        core.update_job(job_id, status="running", started=time.time(),
                        progress=0.0, message="Starting...")

        audio_path = job["audio_path"]
        if job["separate_vocals"]:
            core.update_job(job_id, message="Separating vocals (first run downloads a model; cached afterwards)...")
            audio_path, warning = core.separate_vocals(
                audio_path, job.get("separation_model") or core.DEFAULT_SEPARATION_MODEL)
            if warning:
                core.update_job(job_id, warning=warning)

        started, last_write = time.time(), [0.0]

        def on_progress(done, total):
            now = time.time()
            if now - last_write[0] < 1.0 and done < total:
                return
            last_write[0] = now
            elapsed = now - started
            eta = elapsed / done * (total - done) if done else 0
            core.update_job(
                job_id, progress=done / total,
                message=f"Rendering frame {done:,} of {total:,} | about {fmt_duration(eta)} left",
            )

        part.unlink(missing_ok=True)
        core.render_to_file(
            job["segments"], audio_path, job["background_path"],
            job["background_is_video"], job["settings"], job["fps"],
            part, log_path, on_progress,
        )

        if not part.exists() or part.stat().st_size == 0:
            raise RuntimeError("The encoder finished but produced no video file.")
        os.replace(part, final)                    # rename only after a fully successful render
        core.update_job(job_id, status="completed", progress=1.0,
                        finished=time.time(), message="Completed", error=None)
    except Exception as exc:
        part.unlink(missing_ok=True)
        core.update_job(job_id, status="failed", finished=time.time(),
                        message=str(exc).splitlines()[0][:200] if str(exc) else "Render failed",
                        error=traceback.format_exc()[-3000:])
    finally:
        if holds_slot:
            core.release_render_slot()


if __name__ == "__main__":
    main()
