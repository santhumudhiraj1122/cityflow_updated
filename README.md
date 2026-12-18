# CityFlow API

The existing dashboard remains a standalone Leaflet/OpenStreetMap page. This API adds persistent community incident reports and confirmations.

## Local development

From the project directory (`cityflow_api`):

```powershell
py -m pip install -r requirements.txt
py -m uvicorn app:app --host 127.0.0.1 --port 8000
```

Open `http://127.0.0.1:8000`. The API creates `cityflow_api\cityflow.sqlite3` automatically for local development.

## Responder coordination demo

The public dashboard links to a separate responder page at `http://127.0.0.1:8000/responder`. Reports saved through the API are routed into internal demo queues by report type: traffic and road issues to police; collisions to police, ambulance, and hospital; fires to fire, ambulance, and hospital; and medical emergencies to ambulance and hospital. Other report types default to police. Every report and responder status remains unverified demo data.

The responder page requires accounts configured before the API starts. Run this from the project directory (`cityflow_api`). This PowerShell example creates temporary local demo tokens; keep them private and share them only with authorized testers:

```powershell
$ResponderUsers = [ordered]@{
  "police-demo" = @{ role = "police"; token = (py -c "import secrets; print(secrets.token_urlsafe(32))") }
  "fire-demo" = @{ role = "fire"; token = (py -c "import secrets; print(secrets.token_urlsafe(32))") }
  "ambulance-demo" = @{ role = "ambulance"; token = (py -c "import secrets; print(secrets.token_urlsafe(32))") }
  "hospital-demo" = @{ role = "hospital"; token = (py -c "import secrets; print(secrets.token_urlsafe(32))") }
}
$env:CITYFLOW_RESPONDER_USERS = ConvertTo-Json -InputObject $ResponderUsers -Compress
$ResponderUsers.GetEnumerator() | ForEach-Object { Write-Output "$($_.Key): $($_.Value.token)" }
py -m uvicorn app:app --host 127.0.0.1 --port 8000
```

Sign in at `/responder` with the displayed username and token. All authenticated roles can view all reports; only a role assigned to a report can update that role's status. Updates are visible on the public dashboard, while responder notes are restricted to the authenticated responder page. Accounts are disabled when `CITYFLOW_RESPONDER_USERS` is unset or empty; tokens are hashed in memory after startup and are never stored in the incident database. Restart the API after changing account configuration.

This is not an official dispatch integration: it does not contact police, fire, ambulance, or hospitals, and no agency receives a report. The API has no external identity provider or real-world incident verification. Do not expose this portal or send tokens over the AWS starter's HTTP endpoint; remote use needs HTTPS, managed identity/access control, operational monitoring, and an authorized agency integration.

To attach your current position to an incident, open the report form and choose **Use my GPS**. Allow location access when prompted; coordinates are included only after you submit the report. If permission is unavailable, enter a location manually or select a point on the map.

The report form can search public OpenStreetMap data for nearby police stations and offer directions or a user-initiated phone call when a number is listed. Station listings may be incomplete or unverified. This lookup does not send the incident report to police; no official police submission service is configured.

Click a point on either map to open the route planner with that point as the destination. CityFlow requests your GPS location for the start; review both points, choose **Find route**, then choose **Start trip** to begin GPS-guided directions. If location access is unavailable, enter the start manually or use **Use my location**.

During a GPS trip, voice guidance announces the next maneuver at about 500 m and again near the turn, using the selected language and voices available on the device. Turn directions continue with coarse GPS fixes and are marked approximate; automatic arrival and off-route rerouting wait for GPS accuracy within 100 m. The first tap on the speaker plays a short voice test, even when guidance is already enabled. The full-screen navigation Report button is at the top-right. Re-center/compass uses the latest GPS fix and labels coarse positions approximate. Use the in-navigation **Satellite** toggle to switch between satellite imagery and the street map; tile imagery requires an internet connection. Share sends the current trip coordinates and accuracy only after you tap it, using the device share sheet or clipboard. The moving vehicle marker follows GPS and rotates to the travel heading. Displayed speed is measured by GPS and compared with the route's estimated average speed; this is not a live traffic speed or a posted speed limit.

Choose a country or region in the Country and voice guidance settings to filter the available translated turn-prompt languages. English remains available globally; other languages are offered only where CityFlow has translated prompts. The country and language preferences are saved in this browser. Geocoded destinations and public map listings show the selected-language name alongside the English name when OpenStreetMap provides both. The map also overlays bilingual labels for nearby OpenStreetMap places and administrative regions when that language's name is mapped. Raster basemap labels remain controlled by their tile provider and may not be bilingual; translated labels depend on OpenStreetMap coverage and internet access.

## AWS deployment

The container and CloudFormation template deploy the current app to ECS Fargate with a private, encrypted RDS for PostgreSQL database. RDS generates and stores its database credentials in Secrets Manager. The template restricts the HTTP load balancer to one caller CIDR and does not expose the database publicly.

Prerequisites: Docker Desktop, AWS CLI configured for your account, and an AWS region with at least two availability zones. These steps create billable AWS resources. Do not deploy unless you understand the expected RDS, Fargate, and load-balancer charges.

From the Desktop folder, create an ECR repository, build the image, and push it:

```powershell
$Region = "your-aws-region"
$AccountId = aws sts get-caller-identity --query Account --output text
$Repository = "$AccountId.dkr.ecr.$Region.amazonaws.com/cityflow-api"

aws ecr create-repository --repository-name cityflow-api --region $Region
aws ecr get-login-password --region $Region | docker login --username AWS --password-stdin "$AccountId.dkr.ecr.$Region.amazonaws.com"
docker build -f .\cityflow_api\Dockerfile -t cityflow-api .
docker tag cityflow-api:latest "${Repository}:latest"
docker push "${Repository}:latest"
```

Find your current public IP, then deploy the stack using your IP with `/32`:

```powershell
$ClientCidr = "YOUR_PUBLIC_IP/32"
aws cloudformation deploy `
  --template-file .\cityflow_api\aws\cloudformation.yaml `
  --stack-name cityflow-demo `
  --region $Region `
  --parameter-overrides "ContainerImage=${Repository}:latest" "AllowedClientCidr=$ClientCidr" `
  --capabilities CAPABILITY_IAM
```

Read the `DashboardUrl` stack output after deployment. The template uses HTTP and is for a restricted demo only; add HTTPS, authentication, and incident moderation before allowing general public access. Keep database credentials in Secrets Manager. Never commit credentials or paste them into chat.

The app also supports `DB_HOST`, `DB_PORT`, `DB_NAME`, `DB_USER`, and `DB_PASSWORD` environment variables for cloud database connections. When those are used, connections default to PostgreSQL TLS (`DB_SSLMODE=require`). `DATABASE_URL` remains supported.

## Scope and limitations

Only community-submitted incident reports, browser confirmations, and internal demo responder statuses are stored by this API. This AWS starter currently provisions PostgreSQL only. MongoDB/DocumentDB, Redis, OpenSearch, Kafka/MQTT, self-hosted vector tiles, GeoPandas/GDAL processing, and TensorFlow/PyTorch models are not wired into the app or provisioned. They should be added only with a defined feature and budget; useful AI models also require suitable training data. Public OSM routing does not include live traffic.

Reports remain explicitly unverified demo/community submissions. The API does not authenticate users and must not be presented as an official emergency or traffic feed.
