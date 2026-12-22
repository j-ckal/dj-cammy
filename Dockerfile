# Use Python runtime as a parent image
FROM python:3.15-slim@sha256:614f36057c9e5cc2d5e0f537d9e6986170e27bc010d05aefe969ab3e11da9f5f

# Set working directory in the container
WORKDIR /app

# Install ffmpeg and other dependencies
RUN apt-get update && apt-get install -y \
    ffmpeg \
    libffi-dev \
    libnacl-dev \
    python3-dev \
    && rm -rf /var/lib/apt/lists/*

# Copy the requirements file into the container
COPY requirements.txt .

# Install packages specified in requirements.txt
RUN pip install --no-cache-dir -U -r requirements.txt

# Copy rest of the application code into the container
COPY . .

# Command to run the bot when the container starts
CMD ["./entrypoint.sh"]
