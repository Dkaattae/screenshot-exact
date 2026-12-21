"""Batch virtual try-on on Nebius Serverless AI.

    clothes front + back photos
        -> cutout (rembg, CPU)                      clothes on white
        -> still front, still back (Qwen-Image-Edit) the fixed human wearing them
        -> judge each still (vision LLM)             PASS, or RETRY with a fix -> regenerate
        -> video Job (Wan2.2 first-and-last-frame)   front -> back, back -> front clips
        -> stitch + smooth (CPU)                     one-way 360 turnaround MP4

Every step's result is saved in the run's store (S3 or a local folder) with its state, so a
rerun with the same run ID skips finished work.
"""
