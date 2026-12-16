"""Legrand / BTicino Door Entry application constants.

These values belong to Legrand/BTicino (extracted from the official Door Entry
Android app, com.legrandgroup.c100x 1.8.4). They are NOT covered by this
project's MIT licence and are not the maintainer's work. Keep them only in
this file. Do not log, print or copy them anywhere else.
"""

API_BASE = "https://api.developer.legrand.com"
API_SUBSCRIPTION_KEY = "f36968e522bf4ec3877fa491109d3d14"
CERTIFICATE_TENANT_ID = "199686b5-bef4-4960-8786-7a6b1888fee3"
CERTIFICATE_CLIENT_ID = "c7d272d9-e76a-41b7-824f-a988ad964cf8"
CERTIFICATE_CLIENT_SECRET = "6COxJs+avzPS1/kwr0+DWnNqmej4cw8GArR5AGJtgMc="
B2C_BASE = "https://eliotclouduamprd.b2clogin.com"
B2C_TENANT = "EliotClouduamprd.onmicrosoft.com"
B2C_POLICY = "B2C_1_DoorEliot-C100X-SignUporSignIn"
B2C_CLIENT_ID = "7d11af71-ab98-4832-aa62-6b00bff3bcc8"
B2C_REDIRECT_URI = "com.legrandgroup.c100x://oauth2redirect"
B2C_SCOPE = "openid offline_access https://EliotClouduamprd.onmicrosoft.com/security/access.full"
B2C_USER_AGENT = "NetatmoApp(DoorEntry/v1.8.4) Android(13/Google/sdk_gphone64_arm64)"
SIP_SERVER = "vdesip.bs.iotleg.com"
SIP_PORT = 5228
