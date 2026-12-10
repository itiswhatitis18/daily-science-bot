def publish_instagram_reel(video_path: Path, data: dict) -> str:
    access_token = _require_env("META_ACCESS_TOKEN")
    ig_user_id = _require_env("IG_USER_ID")
    caption = (data.get("ig_caption") or data.get("description") or data.get("title") or "").strip()[:2200]

    # Quick check on IG account & token scope
    acct_resp = requests.get(
        f"{GRAPH_BASE}/{ig_user_id}",
        params={"fields": "id,username", "access_token": access_token},
        timeout=20,
    )
    print(f"[Instagram Debug] Account check ({acct_resp.status_code}): {acct_resp.text[:300]}")

    file_size = video_path.stat().st_size
    init_resp = requests.post(
        f"{GRAPH_BASE}/{ig_user_id}/media",
        params={
            "media_type": "REELS",
            "upload_type": "resumable",
            "caption": caption,
            "share_to_feed": "true",
            "access_token": access_token,
        },
        timeout=30,
    )
    print(f"[Instagram Debug] Init ({init_resp.status_code}): {init_resp.text}")
    if not init_resp.ok:
        raise RuntimeError(f"Instagram Container Init HTTP {init_resp.status_code}: {init_resp.text}")

    init_json = init_resp.json()
    creation_id = init_json.get("id")
    upload_url = init_json.get("uri")
    if not creation_id or not upload_url:
        raise RuntimeError(f"Instagram container response missing id/uri: {init_resp.text}")

    with open(video_path, "rb") as vf:
        up_resp = requests.post(
            upload_url,
            headers={
                "Authorization": f"OAuth {access_token}",
                "offset": "0",
                "file_size": str(file_size),
            },
            data=vf,
            timeout=240,
        )
    print(f"[Instagram Debug] Upload ({up_resp.status_code}): {up_resp.text}")
    if not up_resp.ok:
        raise RuntimeError(f"Instagram Binary Upload HTTP {up_resp.status_code}: {up_resp.text}")

    status_code = ""
    for _ in range(24):
        st_resp = requests.get(
            f"{GRAPH_BASE}/{creation_id}",
            params={"fields": "status_code,status", "access_token": access_token},
            timeout=20,
        )
        if st_resp.ok:
            st_json = st_resp.json()
            status_code = (st_json.get("status_code") or "").upper()
            if status_code == "FINISHED":
                break
            if status_code in {"ERROR", "EXPIRED"}:
                raise RuntimeError(f"Instagram Container Processing Failed: {st_json}")
        time.sleep(5)

    if status_code != "FINISHED":
        raise RuntimeError(f"Instagram Container timed out with status_code={status_code or 'UNKNOWN'}")

    pub_resp = requests.post(
        f"{GRAPH_BASE}/{ig_user_id}/media_publish",
        params={"creation_id": creation_id, "access_token": access_token},
        timeout=30,
    )
    if not pub_resp.ok:
        raise RuntimeError(f"Instagram Media Publish HTTP {pub_resp.status_code}: {pub_resp.text}")

    return str(pub_resp.json().get("id") or creation_id)
esults:
        summary.append(f"• Facebook Reel ID: {results['facebook']}")
    if errors:
        summary.append("\n⚠️ Partial warnings:\n" + "\n".join(errors))

    send_telegram("\n".join(summary))


if __name__ == "__main__":
    main()
