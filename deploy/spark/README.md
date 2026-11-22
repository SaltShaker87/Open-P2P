# Always-On Hosting on the DGX Spark

When you are ready to move Advisor Prep from your Mac to the DGX Spark so multiple advisors can open it remotely from their own computers (one click on a browser bookmark, zero command line):

1. Copy or clone this folder onto the DGX Spark.
2. Create sign-in accounts for each advisor (one time):
   ```bash
   uv run advisor-prep create-user <username> --name "Dr. Name"
   ```
3. Run the one-step always-on installer:
   ```bash
   bash deploy/spark/install-spark-service.sh
   ```

That registers Advisor Prep as an automatic background service. Whenever the Spark is powered on, anyone on the approved network simply clicks their browser bookmark (`http://<spark-ip>:8400`) — no terminal, no local installation, and nothing saved on personal computers.
