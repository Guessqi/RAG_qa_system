
import uvicorn



if __name__ == "__main__":


    try:
        uvicorn.run("app:app", host="0.0.0.0", port=9998, reload=True)
    except Exception as e:
        print(f"应用启动失败: {e}")