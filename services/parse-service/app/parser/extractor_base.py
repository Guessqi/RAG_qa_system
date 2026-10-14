from abc import ABC, abstractmethod
from typing import Any, Dict, List


class BaseParser(ABC):
	@abstractmethod
	def parse(self, file_path: str) -> List[Dict[str, Any]]:
		"""解析文件并返回元素列表，每个元素为包含类型和文本的字典。"""
		raise NotImplementedError()
