from sqlalchemy import URL
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.core.config import settings

# PostgreSQL 异步数据库连接地址
ASYNC_DATABASE_URL = URL.create(
    drivername="postgresql+asyncpg",
    username=settings.db_user,
    password=settings.db_password.get_secret_value(),
    host=settings.db_host,
    port=settings.db_port,
    database=settings.db_name,
)

"""
总体来说要想用sqlalchemy进行异步操作，需要先创建个引擎 create_async_engine，然后再创建会话然后再拿着创建好的会话
去执行数据库操作，创建会话的话要创建会话工厂，从工厂里造一个会话出来也就是async_sessionmaker，会话工厂里面要传入引擎
和会话类，然后在通过会话工厂造出来的会话获取到数据库会话，最后拿着会话去执行数据库操作


先创建异步引擎，再创建会话工厂，通过会话工厂创建会话，最后使用会话操作数据库

"""

# 创建异步数据库引擎
async_engine = create_async_engine(
    ASYNC_DATABASE_URL,  # 数据库url地址
    echo=False,  # 避免记录私有聊天内容及请求参数
    hide_parameters=True,
    pool_size=10,  # 连接池大小
    max_overflow=20,  # 连接池最大溢出数
)
# 创建会话
Async_session = async_sessionmaker(  # 利用会话工厂创建会话，目前的Async_session知识会话工厂的实例
    bind=async_engine,  # 绑定数据库引擎
    class_=AsyncSession,  # 使用的会话类
    expire_on_commit=False,  # 是否在提交后过期，如果设置为True，则在提交后会话中的对象会过期，默认为False不过期不会重新查数据库
)


# 获取数据库会话
async def get_session():  # 通过会话工厂实例获取会话
    async with Async_session() as session:  # 通过会话工厂实例获取会话
        try:  # 抓取 获取会话 失败异常，
            yield session  # 返回会话
        except Exception as e:  # 捕获异常
            await session.rollback()  # 回滚会话
            raise e
        finally:
            await session.close()  # 关闭会话
