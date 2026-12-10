"""Generate enrollment QR in process; no network, no disk, no secret logging."""
import base64
import io
from urllib.parse import quote, urlencode

def enrollment_uri(seed, uid):
    return "otpauth://totp/"+quote("Kurtex:"+str(uid),safe="")+ "?" + urlencode({
        "secret":seed,"issuer":"Kurtex","algorithm":"SHA1","digits":6,"period":30})

def enrollment_qr(seed,uid):
    import qrcode
    qr=qrcode.QRCode(error_correction=qrcode.constants.ERROR_CORRECT_M,box_size=6,border=4)
    qr.add_data(enrollment_uri(seed,uid))
    qr.make(fit=True)
    out=io.BytesIO()
    qr.make_image(fill_color="black",back_color="white").save(out,format="PNG")
    return base64.b64encode(out.getvalue()).decode("ascii")
