from datetime import datetime
import os
from zoneinfo import ZoneInfo
import flask
from flask import Flask, jsonify, request

# --- Monkey patch Flask to support older Flasgger ---
import markupsafe
flask.Markup = markupsafe.Markup
# ----------------------------------------------------

from flasgger import Swagger
import psycopg2
from psycopg2 import errors as pg_errors

from google.cloud import aiplatform
from vertexai.preview import reasoning_engines
from google.cloud import dialogflowcx_v3 as dialogflow
from google.cloud import discoveryengine_v1 as discoveryengine
from google.genai import Client as GeminiClient
from google.cloud.commerce_consumer_procurement_v1 import ConsumerProcurementServiceClient
from google.api_core.exceptions import GoogleAPICallError

app = Flask(__name__)

# Initialize Flasgger Swagger UI
swagger = Swagger(app)

# Configuration from Environment Variables
PROJECT_ID = os.environ.get("GCP_PROJECT_ID", "your-gcp-project-id")
REGION = os.environ.get("GCP_REGION", "us-central1")
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "")
US_EAST_TZ = ZoneInfo("America/New_York")

DB_CONFIG = {
    "dbname": os.environ.get("DB_NAME", "your_db"),
    "user": os.environ.get("DB_USER", "your_user"),
    "password": os.environ.get("DB_PASSWORD", "your_password"),
    "host": os.environ.get("DB_HOST", "localhost"),
    "port": os.environ.get("DB_PORT", "5432"),
}

VALID_SOURCES = {"discovered", "manual"}
VALID_STATUSES = {"Active", "Inactive", "Unknown", "Retired"}


def _now_us_east() -> datetime:
    return datetime.now(US_EAST_TZ)


def _parse_optional_timestamp(value):
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo is not None else value.replace(tzinfo=US_EAST_TZ)
    if isinstance(value, str):
        normalized = value.replace("Z", "+00:00")
        parsed = datetime.fromisoformat(normalized)
        return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=US_EAST_TZ)
    raise ValueError(f"Invalid timestamp value: {value}")


@app.route("/", methods=["GET"])
def health_check():
    """
    Health check endpoint
    ---
    responses:
      200:
        description: Returns active status of the API
        schema:
          type: object
          properties:
            status:
              type: string
            message:
              type: string
    """
    return jsonify({"status": "active", "message": "Ultimate Unified Agent Catalog API is running!"})


@app.route("/agent-requests", methods=["POST"])
def create_agent_request():
    """
    Submit a new agent registration request into agent_requests
    ---
    consumes:
      - application/json
    parameters:
      - in: body
        name: body
        required: true
        schema:
          type: object
          required:
            - agent_name
            - cloud_provider
            - source
            - owner
            - status
            - requested_by
          properties:
            agent_name:
              type: string
            cloud_provider:
              type: string
            cloud_service:
              type: string
            account_id:
              type: string
            project_id:
              type: string
            region:
              type: string
            resource_arn:
              type: string
            resource_uri:
              type: string
            agent_version:
              type: string
            deployment_alias:
              type: string
            deployment_status:
              type: string
            environment:
              type: string
            creation_date:
              type: string
            last_modified:
              type: string
            last_discovered:
              type: string
            source:
              type: string
              enum: [discovered, manual]
            description:
              type: string
            owner:
              type: string
            status:
              type: string
              enum: [Active, Inactive, Unknown, Retired]
            deployed_date:
              type: string
            requested_at:
              type: string
            requested_by:
              type: string
            agent_id:
              type: string
    responses:
      201:
        description: Agent request created
      400:
        description: Validation error
      409:
        description: Duplicate pending request for agent_name and cloud_provider
      500:
        description: Internal server error
    """
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify({"status": "error", "message": "Request body must be valid JSON"}), 400

    required_fields = ["agent_name", "cloud_provider", "source", "owner", "status", "requested_by"]
    missing = [
        field for field in required_fields
        if not isinstance(payload.get(field), str) or not payload.get(field).strip()
    ]
    if missing:
        return jsonify({
            "status": "error",
            "message": f"Missing or empty required fields: {', '.join(missing)}",
        }), 400

    agent_name = payload["agent_name"].strip()
    cloud_provider = payload["cloud_provider"].strip()
    source = payload["source"].strip()
    owner = payload["owner"].strip()
    status = payload["status"].strip()
    requested_by = payload["requested_by"].strip()

    if source not in VALID_SOURCES:
        return jsonify({
            "status": "error",
            "message": f"Invalid source '{source}'. Must be one of: {', '.join(sorted(VALID_SOURCES))}",
        }), 400

    if status not in VALID_STATUSES:
        return jsonify({
            "status": "error",
            "message": f"Invalid status '{status}'. Must be one of: {', '.join(sorted(VALID_STATUSES))}",
        }), 400

    try:
        creation_date = _parse_optional_timestamp(payload.get("creation_date"))
        last_modified = _parse_optional_timestamp(payload.get("last_modified"))
        last_discovered = _parse_optional_timestamp(payload.get("last_discovered"))
        requested_at = _parse_optional_timestamp(payload.get("requested_at")) or _now_us_east()
    except ValueError as exc:
        return jsonify({"status": "error", "message": str(exc)}), 400

    conn = None
    cursor = None
    try:
        conn = psycopg2.connect(**DB_CONFIG)
        cursor = conn.cursor()

        cursor.execute(
            """
            SELECT request_id
            FROM agent_requests
            WHERE LOWER(agent_name) = LOWER(%s)
              AND LOWER(cloud_provider) = LOWER(%s)
              AND request_status = 'Pending'
            LIMIT 1;
            """,
            (agent_name, cloud_provider),
        )
        existing = cursor.fetchone()
        if existing:
            conn.rollback()
            return jsonify({
                "status": "error",
                "message": "A pending request already exists for this agent_name and cloud_provider",
                "existing_request_id": existing[0],
            }), 409

        insert_query = """
            INSERT INTO agent_requests (
                agent_name,
                cloud_provider,
                cloud_service,
                account_id,
                project_id,
                region,
                resource_arn,
                resource_uri,
                agent_version,
                deployment_alias,
                deployment_status,
                environment,
                creation_date,
                last_modified,
                last_discovered,
                source,
                description,
                owner,
                status,
                deployed_date,
                requested_at,
                requested_by,
                request_status,
                agent_id
            ) VALUES (
                %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
                COALESCE(%s, CURRENT_TIMESTAMP),
                COALESCE(%s, CURRENT_TIMESTAMP),
                %s, %s, %s, %s, %s, %s, %s, %s, 'Pending', %s
            )
            RETURNING request_id, request_status, requested_at;
        """

        cursor.execute(
            insert_query,
            (
                agent_name,
                cloud_provider,
                payload.get("cloud_service"),
                payload.get("account_id"),
                payload.get("project_id"),
                payload.get("region"),
                payload.get("resource_arn"),
                payload.get("resource_uri"),
                payload.get("agent_version"),
                payload.get("deployment_alias"),
                payload.get("deployment_status"),
                payload.get("environment"),
                creation_date,
                last_modified,
                last_discovered,
                source,
                payload.get("description"),
                owner,
                status,
                payload.get("deployed_date"),
                requested_at,
                requested_by,
                payload.get("agent_id"),
            ),
        )

        created = cursor.fetchone()
        conn.commit()

        return jsonify({
            "status": "success",
            "message": "Agent request submitted",
            "request_id": created[0],
            "request_status": created[1],
            "requested_at": created[2].isoformat() if hasattr(created[2], "isoformat") else str(created[2]),
        }), 201

    except pg_errors.UniqueViolation:
        if conn:
            conn.rollback()
        return jsonify({
            "status": "error",
            "message": "A pending request already exists for this agent_name and cloud_provider",
        }), 409
    except Exception as e:
        if conn:
            conn.rollback()
        return jsonify({"status": "error", "message": str(e)}), 500
    finally:
        if cursor:
            cursor.close()
        if conn:
            conn.close()


@app.route("/sync-agents", methods=["POST"])
def trigger_sync():
    """
    Sync all native GCP, AI Studio, and Marketplace-procured AI agents into database
    ---
    responses:
      200:
        description: Successfully pulled and upserted all ecosystem agents
        schema:
          type: object
          properties:
            status:
              type: string
            synced_count:
              type: integer
      500:
        description: Internal server error or connection failure
    """
    try:
        retrieved_agents = []
        
        # 1. Discover Vertex AI Reasoning Engines / Agent Engines
        try:
            aiplatform.init(project=PROJECT_ID, location=REGION)
            engines = reasoning_engines.ReasoningEngine.list()
            for engine in engines:
                resource_name = getattr(engine, "resource_name", None) or getattr(engine, "name", "")
                engine_id = resource_name.split("/")[-1] if resource_name else "unknown-id"
                display_name = getattr(engine, "display_name", f"ReasoningEngine-{engine_id}")
                gca_res = getattr(engine, "gca_resource", None)
                description = getattr(gca_res, "description", None) or "Vertex AI Managed Reasoning Engine Agent."
                
                retrieved_agents.append({
                    "agent_id": f"agt-vertex-{PROJECT_ID}-{engine_id}",
                    "agent_name": display_name,
                    "description": description,
                    "cloud_provider": "GCP",
                    "cloud_service": "Vertex AI Reasoning Engine",
                    "account_id": PROJECT_ID,
                    "project_id": PROJECT_ID,
                    "region": REGION,
                    "resource_arn": resource_name,
                    "resource_uri": f"https://{REGION}-aiplatform.googleapis.com/v1/{resource_name}",
                    "agent_version": "v1.0.0",
                    "deployment_alias": "production",
                    "deployment_status": "ACTIVE",
                    "environment": "production",
                    "creation_date": _now_us_east().isoformat(),
                    "last_modified": _now_us_east().isoformat(),
                    "last_discovered": _now_us_east().isoformat()
                })
        except Exception as e:
            print(f"Warning: Error fetching Vertex AI Reasoning Engines: {e}")

        # 2. Discover Dialogflow CX Agents
        try:
            client_options = {"api_endpoint": f"{REGION}-dialogflow.googleapis.com"}
            df_client = dialogflow.AgentsClient(client_options=client_options)
            parent = f"projects/{PROJECT_ID}/locations/{REGION}"
            
            for agent in df_client.list_agents(parent=parent):
                agent_id = agent.name.split("/")[-1]
                retrieved_agents.append({
                    "agent_id": f"agt-df-{PROJECT_ID}-{agent_id}",
                    "agent_name": agent.display_name,
                    "description": agent.description or "Dialogflow CX Conversational Agent",
                    "cloud_provider": "GCP",
                    "cloud_service": "Dialogflow CX",
                    "account_id": PROJECT_ID,
                    "project_id": PROJECT_ID,
                    "region": REGION,
                    "resource_arn": agent.name,
                    "resource_uri": f"https://{REGION}-dialogflow.googleapis.com/v3/{agent.name}",
                    "agent_version": "v1.0.0",
                    "deployment_alias": "production",
                    "deployment_status": "ACTIVE",
                    "environment": "production",
                    "creation_date": _now_us_east().isoformat(),
                    "last_modified": _now_us_east().isoformat(),
                    "last_discovered": _now_us_east().isoformat()
                })
        except Exception as e:
            print(f"Warning: Error fetching Dialogflow CX agents: {e}")

        # 3. Discover Vertex AI Agent Builder / Discovery Engines
        try:
            eb_client = discoveryengine.EngineServiceClient()
            parent_path = eb_client.common_location_path(project=PROJECT_ID, location=REGION)
            
            for engine in eb_client.list_engines(parent=parent_path):
                engine_id = engine.name.split("/")[-1]
                retrieved_agents.append({
                    "agent_id": f"agt-eb-{PROJECT_ID}-{engine_id}",
                    "agent_name": engine.display_name,
                    "description": "Vertex AI Agent Builder / Discovery Engine App",
                    "cloud_provider": "GCP",
                    "cloud_service": "Vertex AI Agent Builder",
                    "account_id": PROJECT_ID,
                    "project_id": PROJECT_ID,
                    "region": REGION,
                    "resource_arn": engine.name,
                    "resource_uri": f"https://discoveryengine.googleapis.com/v1/{engine.name}",
                    "agent_version": "v1.0.0",
                    "deployment_alias": "production",
                    "deployment_status": "ACTIVE",
                    "environment": "production",
                    "creation_date": _now_us_east().isoformat(),
                    "last_modified": _now_us_east().isoformat(),
                    "last_discovered": _now_us_east().isoformat()
                })
        except Exception as e:
            print(f"Warning: Error fetching Vertex AI Agent Builder engines: {e}")

        # 4. Discover Google AI Studio / Gemini API Managed Agents
        try:
            if GEMINI_API_KEY:
                gemini_client = GeminiClient(api_key=GEMINI_API_KEY)
                for agent in gemini_client.agents.list():
                    agent_id = getattr(agent, "id", "unknown-ai-studio-agent")
                    retrieved_agents.append({
                        "agent_id": f"agt-aistudio-{agent_id}",
                        "agent_name": getattr(agent, "display_name", agent_id),
                        "description": getattr(agent, "description", "Google AI Studio Managed Agent"),
                        "cloud_provider": "Google AI Studio / Gemini API",
                        "cloud_service": "Gemini Managed Agents",
                        "account_id": "ai-studio-account",
                        "project_id": PROJECT_ID,
                        "region": "global",
                        "resource_arn": f"agents/{agent_id}",
                        "resource_uri": f"https://generativelanguage.googleapis.com/v1beta/agents/{agent_id}",
                        "agent_version": "v1.0.0",
                        "deployment_alias": "developer-sandbox",
                        "deployment_status": "ACTIVE",
                        "environment": "development",
                        "creation_date": _now_us_east().isoformat(),
                        "last_modified": _now_us_east().isoformat(),
                        "last_discovered": _now_us_east().isoformat()
                    })
        except Exception as e:
            print(f"Warning: Error fetching Google AI Studio Managed Agents: {e}")

        # 5. Discover Google Cloud Marketplace / Partner Entitlements
        try:
            market_client = ConsumerProcurementServiceClient()
            parent_scope = f"projects/{PROJECT_ID}"
            for entitlement in market_client.list_entitlements(parent=parent_scope):
                entitlement_id = entitlement.name.split("/")[-1]
                retrieved_agents.append({
                    "agent_id": f"agt-market-{PROJECT_ID}-{entitlement_id}",
                    "agent_name": entitlement.name,
                    "description": "Third-party Partner AI Solution procured via Google Cloud Marketplace",
                    "cloud_provider": "Google Cloud Marketplace",
                    "cloud_service": "Cloud Commerce Procurement",
                    "account_id": PROJECT_ID,
                    "project_id": PROJECT_ID,
                    "region": "global",
                    "resource_arn": entitlement.name,
                    "resource_uri": f"https://cloudcommerceprocurement.googleapis.com/v1/{entitlement.name}",
                    "agent_version": "v1.0.0",
                    "deployment_alias": "marketplace-prod",
                    "deployment_status": str(entitlement.state),
                    "environment": "production",
                    "creation_date": _now_us_east().isoformat(),
                    "last_modified": _now_us_east().isoformat(),
                    "last_discovered": _now_us_east().isoformat()
                })
        except Exception as e:
            print(f"Warning: Error fetching Cloud Marketplace entitlements: {e}")

        # Connect to Database and Upsert All Retrieved Agents
        conn = psycopg2.connect(**DB_CONFIG)
        cursor = conn.cursor()

        upsert_query = """
            INSERT INTO agents (
                agent_id, agent_name, description, cloud_provider, cloud_service, 
                account_id, project_id, region, resource_arn, resource_uri, 
                agent_version, deployment_alias, deployment_status, environment, 
                creation_date, last_modified, last_discovered
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (agent_id) DO UPDATE SET
                agent_name = EXCLUDED.agent_name,
                description = EXCLUDED.description,
                deployment_status = EXCLUDED.deployment_status,
                last_modified = EXCLUDED.last_modified,
                last_discovered = EXCLUDED.last_discovered;
        """

        for agent in retrieved_agents:
            cursor.execute(upsert_query, (
                agent["agent_id"], agent["agent_name"], agent["description"],
                agent["cloud_provider"], agent["cloud_service"], agent["account_id"],
                agent["project_id"], agent["region"], agent["resource_arn"],
                agent["resource_uri"], agent["agent_version"], agent["deployment_alias"],
                agent["deployment_status"], agent["environment"], agent["creation_date"],
                agent["last_modified"], agent["last_discovered"]
            ))

        conn.commit()
        cursor.close()
        conn.close()

        return jsonify({"status": "success", "synced_count": len(retrieved_agents), "agents": retrieved_agents}), 200

    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 500

if __name__ == "__main__":
    port = int(os.environ.get("PORT", 8080))
    app.run(host="0.0.0.0", port=port)
