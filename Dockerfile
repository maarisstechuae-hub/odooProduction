FROM odoo:18.0

USER root

# Install system dependencies (LibreOffice for document conversions)
RUN apt-get update && apt-get install -y --no-install-recommends \
    libreoffice \
    && rm -rf /var/lib/apt/lists/*

# Copy requirements and install custom Python libraries
COPY requirements.txt /tmp/requirements.txt
RUN pip3 install --no-cache-dir --break-system-packages -r /tmp/requirements.txt

# Copy configuration and custom addons folder
COPY ./odoo.conf /etc/odoo/odoo.conf
COPY ./custom-addons /mnt/extra-addons

# Ensure odoo user owns the custom directories and config
RUN chown -R odoo:odoo /mnt/extra-addons /etc/odoo/odoo.conf

USER odoo

EXPOSE 8069