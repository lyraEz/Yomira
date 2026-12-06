# GPU image for Anime4K A+A (HQ): ffmpeg with libplacebo (Vulkan) and NVENC, plus the job script.
# Used as is by RunPod Serverless and as the base of the Modal function (modal_app.py).
FROM ubuntu:24.04

# The NVIDIA container runtime mounts the Vulkan driver only with the "graphics" capability, and
# NVENC only with "video". Without them Anime4K (Vulkan) cannot run on the GPU.
ENV NVIDIA_VISIBLE_DEVICES=all \
    NVIDIA_DRIVER_CAPABILITIES=all \
    DEBIAN_FRONTEND=noninteractive \
    PYTHONUNBUFFERED=1

# No mesa-vulkan-drivers on purpose: the only Vulkan device must be the NVIDIA GPU, never llvmpipe.
RUN apt-get update \
 && apt-get install -y --no-install-recommends ffmpeg libvulkan1 vulkan-tools python3 python3-pip ca-certificates \
 && rm -rf /var/lib/apt/lists/*

RUN pip3 install --no-cache-dir --break-system-packages requests==2.32.3 runpod==1.7.9

WORKDIR /app
COPY enhance.py runpod_handler.py ./
COPY shaders ./shaders

CMD ["python3", "-u", "runpod_handler.py"]
